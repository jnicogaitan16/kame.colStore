"""
API del checkout de órdenes.

Prefijo: /api/orders/
"""

from __future__ import annotations

import logging
from urllib.parse import quote
from django.conf import settings

from django.db import IntegrityError
from django.db.transaction import atomic, on_commit
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page, never_cache
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.exceptions import ValidationError
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.permissions import AllowAny
from rest_framework.throttling import AnonRateThrottle


class CheckoutThrottle(AnonRateThrottle):
    scope = "checkout"


class StockValidateThrottle(AnonRateThrottle):
    scope = "stock_validate"

from apps.catalog.models import ProductVariant
from apps.catalog.services.discount import get_product_discount_info
from apps.orders.models import Order

from apps.orders.constants import CITY_CHOICES
from apps.orders.serializers import CheckoutSerializer
from apps.orders.services.create_order_from_cart import create_order_from_cart, resolve_customer_from_checkout
from apps.orders.services.shipping import calculate_shipping_cost

from apps.orders.services.cart_validation import validate_cart_stock
from apps.orders.services.wompi import (
    cop_to_wompi_cents,
    generate_integrity_signature,
    validate_webhook_signature,
)



logger = logging.getLogger(__name__)


# Helper to normalize stock result for warnings/hints
def _normalize_stock_result(result: dict) -> tuple[dict, dict]:
    """Return (warnings_by_variant_id, hints_by_variant_id) with string keys.

    Supports these shapes:
      - result['warnings'] as {variant_id: {requested, available, message?}}
      - result['warnings'] as [{variant_id|product_variant_id, requested, available, message?}, ...]
      - same for result['hints']
    """

    def _to_map(raw):
        if not raw:
            return {}

        # Map already
        if isinstance(raw, dict):
            out = {}
            for k, v in raw.items():
                try:
                    vid = str(int(k))
                except Exception:
                    continue
                out[vid] = v if isinstance(v, dict) else {"message": str(v)}
            return out

        # List of rows
        if isinstance(raw, list):
            out = {}
            for row in raw:
                if not isinstance(row, dict):
                    continue
                vid = row.get("variant_id")
                if vid is None:
                    vid = row.get("product_variant_id")
                if vid is None:
                    continue
                try:
                    vid_s = str(int(vid))
                except Exception:
                    continue

                requested = row.get("requested")
                available = row.get("available")
                message = row.get("message") or row.get("error")

                data = {}
                if requested is not None:
                    try:
                        data["requested"] = int(requested)
                    except Exception:
                        pass
                if available is not None:
                    try:
                        data["available"] = int(available)
                    except Exception:
                        pass
                if message:
                    data["message"] = str(message)

                out[vid_s] = data or {"message": "Stock insuficiente"}
            return out

        return {}

    warnings_by_variant_id = _to_map((result or {}).get("warningsByVariantId") or (result or {}).get("warnings"))
    hints_by_variant_id = _to_map((result or {}).get("hintsByVariantId") or (result or {}).get("hints"))

    # Never show a hint when there is already a warning for that variant
    if warnings_by_variant_id and hints_by_variant_id:
        for k in list(warnings_by_variant_id.keys()):
            hints_by_variant_id.pop(k, None)

    return warnings_by_variant_id, hints_by_variant_id



class CitiesAPIView(APIView):
    """
    GET /api/orders/cities/

    Devuelve el catálogo de ciudades basado en CITY_CHOICES.
    """

    @method_decorator(cache_page(60 * 60 * 24))
    def get(self, request, *args, **kwargs):
        cities = [{"code": code, "label": label} for code, label in CITY_CHOICES]
        return Response({"cities": cities})


@method_decorator(csrf_exempt, name="dispatch")
class StockValidateAPIView(APIView):
    """POST /api/orders/stock-validate/

    Validates that the requested items are sellable given current stock.
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [StockValidateThrottle]

    @method_decorator(never_cache)
    def post(self, request, *args, **kwargs):
        raw_items = request.data.get("items")

        # Contract: items is required and must be a list.
        # If it's an empty list, we return 200 with empty maps (no guessing needed in frontend).
        if raw_items is None or not isinstance(raw_items, list):
            return Response(
                {
                    "ok": False,
                    "warningsByVariantId": {},
                    "hintsByVariantId": {},
                    "error": "items es requerido y debe ser una lista.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if raw_items == []:
            return Response(
                {
                    "ok": True,
                    "warningsByVariantId": {},
                    "hintsByVariantId": {},
                },
                status=status.HTTP_200_OK,
            )

        # Normalize input (only what the service needs)
        normalized = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            vid = it.get("product_variant_id")
            qty = it.get("quantity")
            try:
                vid_int = int(vid)
            except (TypeError, ValueError):
                vid_int = None
            try:
                qty_int = int(qty)
            except (TypeError, ValueError):
                qty_int = 0

            if vid_int is None or vid_int <= 0 or qty_int <= 0:
                continue

            normalized.append({"product_variant_id": vid_int, "quantity": qty_int})

        if not normalized:
            return Response(
                {
                    "ok": False,
                    "warningsByVariantId": {},
                    "hintsByVariantId": {},
                    "error": "items debe incluir al menos un product_variant_id válido.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            # Contract: MUST use the same service as checkout, no parallel logic here.
            result = validate_cart_stock(normalized)
            warnings_by_variant_id, hints_by_variant_id = _normalize_stock_result(result)
            ok_all = not bool(warnings_by_variant_id)

            return Response(
                {
                    "ok": ok_all,
                    "warningsByVariantId": warnings_by_variant_id,
                    "hintsByVariantId": hints_by_variant_id,
                },
                status=status.HTTP_200_OK,
            )

        except ValidationError:
            # Let DRF return a 400 with JSON details
            raise

        except DjangoValidationError as e:
            # Reintentar usando la fuente de verdad (InventoryPool) y el servicio compartido
            try:
                result = validate_cart_stock(normalized)
                warnings_by_variant_id, hints_by_variant_id = _normalize_stock_result(result)
                ok_all = not bool(warnings_by_variant_id)

                return Response(
                    {
                        "ok": ok_all,
                        "warningsByVariantId": warnings_by_variant_id,
                        "hintsByVariantId": hints_by_variant_id,
                    },
                    status=status.HTTP_200_OK,
                )
            except Exception:
                # If fallback fails, return a controlled 400 instead of 500
                payload = {
                    "ok": False,
                    "warningsByVariantId": {},
                    "hintsByVariantId": {},
                    "error": "Error de validación al validar stock.",
                }
                if settings.DEBUG:
                    payload["debug_error"] = str(e)
                return Response(payload, status=status.HTTP_400_BAD_REQUEST)

        except Exception as e:
            logger.exception("stock-validate: unexpected error")

            payload = {
                "ok": False,
                "warningsByVariantId": {},
                "hintsByVariantId": {},
                "error": "Error inesperado al validar stock.",
            }

            if settings.DEBUG:
                payload["debug_error"] = str(e)

            return Response(payload, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ShippingQuoteAPIView(APIView):
    """GET /api/orders/shipping-quote/?city_code=...&subtotal=..."""

    @method_decorator(never_cache)
    def get(self, request, *args, **kwargs):
        city_code = (request.query_params.get("city_code") or "").strip()
        subtotal_raw = request.query_params.get("subtotal")

        if not city_code or subtotal_raw is None:
            return Response(
                {"detail": "city_code y subtotal son requeridos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if city_code not in CITY_CODES:
            return Response(
                {"detail": "city_code inválido."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            subtotal = int(subtotal_raw)
        except (TypeError, ValueError):
            return Response(
                {"detail": "subtotal debe ser un entero válido."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if subtotal < 0:
            return Response(
                {"detail": "subtotal no puede ser negativo."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        amount = int(
            calculate_shipping_cost(subtotal=subtotal, city_code=city_code)
        )

        return Response(
            {
                "amount": amount,
                "label": "Envío estándar",
            }
        )


CITY_CODES = {code for code, _label in CITY_CHOICES}


@method_decorator(csrf_exempt, name="dispatch")
class CheckoutAPIView(APIView):
    """
    POST /api/orders/checkout/
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [CheckoutThrottle]

    @method_decorator(never_cache)
    def post(self, request, *args, **kwargs):
        serializer = CheckoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # 1) Tomar payload del request (fuente de verdad para snapshot/form_data)
        raw = request.data if isinstance(request.data, dict) else {}
        payload_customer = raw.get("customer") or {}
        shipping_address = raw.get("shipping_address") or {}

        # Items deben venir del request tal cual (preservando unit_price si lo envían)
        raw_items = raw.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValidationError(
                {"items": ["El checkout debe incluir items válidos (no vacíos)."]}
            )

        # 2) Normalizar form_data SOLO desde el request (no desde Customer)
        #    Nota: el serializer ya valida/normaliza documento y teléfono; usamos request como fuente,
        #    pero con los alias soportados (cedula / document_number).
        form_data = {
            "full_name": (payload_customer.get("full_name") or "").strip(),
            "document_type": (payload_customer.get("document_type") or "CC").strip() or "CC",
            "cedula": (
                (payload_customer.get("cedula") or payload_customer.get("document_number") or payload_customer.get("document") or "")
            ).strip(),
            "email": (payload_customer.get("email") or "").strip().lower(),
            "phone": (payload_customer.get("phone") or "").strip(),
            "city_code": (shipping_address.get("city_code") or "").strip(),
            "address": (shipping_address.get("address") or "").strip(),
            "notes": (shipping_address.get("notes") or "") or "",
        }

        # 2.1) Validar city_code (errores de input deben ser 400)
        if form_data["city_code"] and form_data["city_code"] not in CITY_CODES:
            raise ValidationError({"city_code": ["Ciudad inválida."]})

        # 3) Resolver customer (Documento manda) SOLO con payload_customer
        customer = resolve_customer_from_checkout(payload_customer)

        # 4) Construir cart_items para el servicio (variant + qty + unit_price)
        normalized = []
        variant_ids = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            vid = it.get("product_variant_id")
            qty = it.get("quantity")
            unit_price = it.get("unit_price")
            try:
                vid_int = int(vid)
            except (TypeError, ValueError):
                vid_int = None
            try:
                qty_int = int(qty)
            except (TypeError, ValueError):
                qty_int = 0
            try:
                unit_price_int = int(unit_price) if unit_price is not None else None
            except (TypeError, ValueError):
                unit_price_int = None

            normalized.append(
                {
                    "product_variant_id": vid_int,
                    "quantity": qty_int,
                    "unit_price": unit_price_int,
                }
            )
            if vid_int is not None:
                variant_ids.append(vid_int)

        if not variant_ids:
            raise ValidationError(
                {"items": ["items debe incluir al menos un product_variant_id válido."]}
            )

        variants = ProductVariant.objects.select_related("product").filter(id__in=variant_ids)
        variants_by_id = {v.id: v for v in variants}

        missing_variant_ids = [vid for vid in variant_ids if vid not in variants_by_id]
        if missing_variant_ids:
            raise ValidationError(
                {"items": [f"Algunos product_variant_id no existen: {missing_variant_ids}"]}
            )

        cart_items = []
        subtotal = 0
        for row in normalized:
            vid = row.get("product_variant_id")
            variant = variants_by_id.get(vid)
            qty = int(row.get("quantity") or 0)
            if variant is None:
                # Ya validamos missing_variant_ids arriba, pero mantenemos guardrail
                raise ValidationError({"items": [f"product_variant_id inválido: {vid}"]})
            if qty <= 0:
                raise ValidationError(
                    {"items": ["quantity debe ser mayor a 0 para todos los items."]}
                )

            # Precio siempre desde el backend — ignorar unit_price del frontend (S6)
            product = getattr(variant, "product", None)
            original_price = int(getattr(product, "price", 0) or 0)

            # Aplicar descuento activo si existe
            discount_info = get_product_discount_info(product) if product else None
            effective_price = discount_info["discount_price"] if discount_info else original_price

            cart_items.append(
                {
                    "product_variant": variant,
                    "qty": qty,
                    "unit_price": int(effective_price),
                    "original_price": int(original_price),
                    "product_variant_id": vid,
                }
            )
            subtotal += int(effective_price) * qty

        if not cart_items:
            raise ValidationError(
                {"items": ["El checkout debe incluir items válidos (quantity > 0)."]}
            )

        payment_method = raw.get("payment_method")
        if not isinstance(payment_method, str) or not payment_method.strip():
            payment_method = "transferencia"
        else:
            payment_method = payment_method.strip()

        # ✅ Validar stock con pool (InventoryPool) antes de crear la orden
        stock_payload = [
            {"product_variant_id": int(ci["product_variant_id"]), "quantity": int(ci["qty"])}
            for ci in cart_items
        ]
        stock_result = validate_cart_stock(stock_payload)
        warnings_raw = stock_result.get("warningsByVariantId") or stock_result.get("warnings") or {}
        if warnings_raw:
            # Bloquear checkout si hay stock insuficiente, devolviendo detalle por variante
            raise ValidationError(
                {
                    "items": ["Stock insuficiente para uno o más productos."],
                    "warningsByVariantId": warnings_raw,
                }
            )

        try:
            with atomic():
                order = create_order_from_cart(
                    customer=customer,
                    cart_items=cart_items,
                    form_data=form_data,
                    subtotal=int(subtotal),
                    payment_method=payment_method,
                )
        except ValidationError:
            # Dejar que DRF lo convierta a 400 con detalle (no atraparlo como 500)
            raise
        except IntegrityError as e:
            logger.exception("checkout: IntegrityError")

            payload = {
                "detail": "No se pudo crear la orden por una restricción de datos.",
                "code": "integrity_error",
            }

            if settings.DEBUG:
                payload["error"] = str(e)

            return Response(payload, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.exception("checkout: unexpected error")

            payload = {"detail": "Error inesperado al crear la orden."}

            if settings.DEBUG:
                payload["error"] = str(e)

            return Response(payload, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # Instrucciones de pago (sin pasarela)
        payment_reference = order.payment_reference or ""
        payment_method = getattr(order, "payment_method", "") or payment_method

        payment_instructions = (
            "Tu pedido fue creado. "
            f"Paga por {payment_method} usando esta referencia: {payment_reference}. "
            "Una vez realizado el pago, envíanos el comprobante para confirmar."
        )

        # WhatsApp opcional (si configuras un número de soporte en settings)
        whatsapp_link = None
        support_number = getattr(settings, "WHATSAPP_SUPPORT_NUMBER", None)
        if support_number:
            msg = (
                f"Hola, quiero confirmar el pago de mi pedido #{order.id}. "
                f"Referencia: {payment_reference}."
            )
            whatsapp_link = f"https://wa.me/{support_number}?text={quote(msg)}"

        return Response(
            {
                "order_id": order.id,
                "payment_reference": payment_reference,
                "status": getattr(order, "status", ""),
                "payment_instructions": payment_instructions,
                "whatsapp_link": whatsapp_link,
                # Totales (útiles para UI)
                "subtotal": int(order.subtotal or 0),
                "shipping_cost": int(order.shipping_cost or 0),
                "total": int(order.total or 0),
            },
            status=status.HTTP_201_CREATED,
        )


# ---------------------------------------------------------------------------
# Wompi — Pasarela de pagos
# ---------------------------------------------------------------------------

class WompiSignatureAPIView(APIView):
    """GET /api/wompi-signature/?reference=<ref>

    Genera la firma de integridad para el Widget de Wompi.
    La referencia de pago actúa como token de acceso — no requiere auth adicional.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    @method_decorator(never_cache)
    def get(self, request, *args, **kwargs):
        reference = request.query_params.get("reference", "").strip()
        if not reference:
            return Response(
                {"detail": "reference es requerido."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            order = Order.objects.get(payment_reference=reference)
        except Order.DoesNotExist:
            return Response(
                {"detail": "Orden no encontrada."},
                status=status.HTTP_404_NOT_FOUND
            )

        if order.status not in (Order.Status.PENDING_PAYMENT, Order.Status.CREATED):
            return Response(
                {"detail": "La orden no está pendiente de pago."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        amount_in_cents = cop_to_wompi_cents(int(order.total or 0))
        currency = "COP"
        integrity = generate_integrity_signature(reference, amount_in_cents, currency)

        return Response({
            "reference": reference,
            "amount_in_cents": amount_in_cents,
            "currency": currency,
            "integrity": integrity,
            "public_key": settings.WOMPI_PUBLIC_KEY,
        })


@method_decorator(csrf_exempt, name="dispatch")
class WompiWebhookAPIView(APIView):
    """POST /api/orders/wompi-webhook/

    Recibe eventos de Wompi (transaction.updated).
    Valida la firma antes de procesar.
    Idempotente: Wompi puede reenviar el mismo evento múltiples veces.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = []  # Los servidores de Wompi no deben ser throttleados

    @method_decorator(never_cache)
    def post(self, request, *args, **kwargs):
        data = request.data
        if not isinstance(data, dict):
            return Response({"detail": "Payload inválido."}, status=status.HTTP_400_BAD_REQUEST)

        event = data.get("event", "")
        signature_obj = data.get("signature") or {}
        timestamp_raw = data.get("timestamp")
        checksum = signature_obj.get("checksum", "")
        properties = signature_obj.get("properties") or []

        try:
            timestamp = int(timestamp_raw or 0)
        except (TypeError, ValueError):
            timestamp = 0

        # SECURITY: no loguear checksum ni properties (evita filtrar material de verificación de firma).
        logger.info("Wompi webhook recibido event=%s timestamp=%s", event, timestamp)

        if not validate_webhook_signature(data, properties, checksum, timestamp):
            return Response({"detail": "Firma inválida."}, status=status.HTTP_401_UNAUTHORIZED)

        # Solo procesamos transaction.updated
        if event != "transaction.updated":
            return Response({"ok": True})

        transaction_data = data.get("data", {}).get("transaction", {})
        transaction_id = str(transaction_data.get("id", "") or "")
        tx_status = str(transaction_data.get("status", "") or "")
        reference = str(transaction_data.get("reference", "") or "")
        amount_in_cents = int(transaction_data.get("amount_in_cents", 0) or 0)

        if not reference:
            return Response({"ok": True})

        try:
            order = Order.objects.get(payment_reference=reference)
        except Order.DoesNotExist:
            logger.warning("Wompi webhook: orden no encontrada para reference=%s", reference)
            return Response({"ok": True})

        # Verificar que el monto coincide con el total de la orden
        expected_cents = cop_to_wompi_cents(int(order.total or 0))
        if amount_in_cents != expected_cents:
            logger.warning(
                "Wompi webhook: monto inválido para orden #%s esperado=%s recibido=%s",
                order.id,
                expected_cents,
                amount_in_cents,
            )
            return Response({"detail": "Monto inválido."}, status=status.HTTP_400_BAD_REQUEST)

        # Guardar transaction_id (siempre, para trazabilidad)
        if transaction_id:
            Order.objects.filter(pk=order.pk).update(wompi_transaction_id=transaction_id)

        if tx_status == "APPROVED":
            try:
                order.confirm_payment()
                logger.info("Wompi webhook: pago confirmado para orden #%s", order.id)
            except Exception:
                logger.exception("Wompi webhook: error al confirmar pago de orden #%s", order.id)
                return Response(
                    {"detail": "Error al confirmar pago."},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
        elif tx_status in ("DECLINED", "ERROR"):
            if order.status == Order.Status.PENDING_PAYMENT:
                order_id = order.pk
                Order.objects.filter(pk=order.pk).update(status=Order.Status.CANCELLED)
                logger.info(
                    "Wompi webhook: orden #%s cancelada (status Wompi=%s)",
                    order.id,
                    tx_status,
                )

                def _send_declined_email() -> None:
                    logger.info(
                        "Ejecutando callback post-commit de pago declinado para order_id=%s",
                        order_id,
                    )
                    try:
                        from apps.notifications.emails import send_payment_declined_email

                        fresh_order = Order.objects.get(pk=order_id)
                        send_payment_declined_email(fresh_order, wompi_status=tx_status)
                    except Exception:
                        logger.exception(
                            "Fallo enviando email de pago declinado order_id=%s",
                            order_id,
                        )

                on_commit(_send_declined_email)

        return Response({"ok": True})


class TransactionStatusAPIView(APIView):
    """GET /api/transaction-status/<reference>/

    Devuelve el estado de una orden por su payment_reference.
    Usado por la página de resultado post-pago.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    @method_decorator(never_cache)
    def get(self, request, reference, *args, **kwargs):
        reference = str(reference or "").strip()
        if not reference:
            return Response(
                {"detail": "reference es requerido."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            order = Order.objects.get(payment_reference=reference)
        except Order.DoesNotExist:
            return Response(
                {"detail": "Orden no encontrada."},
                status=status.HTTP_404_NOT_FOUND
            )

        return Response({
            "order_id": order.id,
            "payment_reference": order.payment_reference,
            "status": order.status,
            "wompi_transaction_id": getattr(order, "wompi_transaction_id", "") or "",
            "total": int(order.total or 0),
            "subtotal": int(order.subtotal or 0),
            "shipping_cost": int(order.shipping_cost or 0),
        })
