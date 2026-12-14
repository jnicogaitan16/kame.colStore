"""
Discount resolution service.

Finds the best active discount rule for a given product, considering
scope hierarchy: PRODUCT > CATEGORY > DEPARTMENT > STORE_WIDE.

Performance: active rules are loaded once and cached (5 min) instead of
querying per-product (N+1).
"""
from __future__ import annotations

import math
from decimal import Decimal
from typing import NamedTuple

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from apps.catalog.models import DiscountRule

ACTIVE_DISCOUNTS_CACHE_KEY = "kamecol:active_discount_rules"
ACTIVE_DISCOUNTS_CACHE_TTL = 300  # 5 minutes


class AppliedDiscount(NamedTuple):
    """Result of applying a discount to a product price."""
    original_price: Decimal
    discount_price: int          # final price in COP (int)
    discount_percentage: int     # e.g. 15 (for display)
    discount_amount: int         # savings in COP (int)
    rule_name: str
    rule_id: int


def _load_active_rules() -> list[DiscountRule]:
    """Load all currently active discount rules in a single query, cached."""
    rules = cache.get(ACTIVE_DISCOUNTS_CACHE_KEY)
    if rules is not None:
        return rules

    now = timezone.now()
    rules = list(
        DiscountRule.objects
        .filter(is_active=True, starts_at__lte=now)
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gte=now))
        .select_related("category", "department", "product")
        .order_by("-priority", "-pk")
    )
    cache.set(ACTIVE_DISCOUNTS_CACHE_KEY, rules, ACTIVE_DISCOUNTS_CACHE_TTL)
    return rules


def invalidate_discount_cache() -> None:
    """Call this when discount rules are created/updated/deleted."""
    cache.delete(ACTIVE_DISCOUNTS_CACHE_KEY)


def get_active_discount(product) -> DiscountRule | None:
    """Return the highest-priority active discount rule for a product.

    Priority order:
    1. Product-specific rules (scope=product, matching product)
    2. Category rules (scope=category, matching category)
    3. Department rules (scope=department, matching department)
    4. Store-wide rules (scope=store_wide)

    Within the same scope, higher `priority` field wins (already sorted).
    """
    all_rules = _load_active_rules()
    if not all_rules:
        return None

    category = getattr(product, "category", None)
    category_id = getattr(category, "pk", None) if category else None
    department = getattr(category, "department", None) if category else None
    department_id = getattr(department, "pk", None) if department else None
    product_id = getattr(product, "pk", None)

    # Rules are pre-sorted by -priority, -pk. Find the best match.
    best: DiscountRule | None = None
    best_scope_weight = -1

    for rule in all_rules:
        scope = rule.scope
        match = False
        weight = 0

        if scope == DiscountRule.Scope.PRODUCT and rule.product_id == product_id:
            match = True
            weight = 40
        elif scope == DiscountRule.Scope.CATEGORY and category_id and rule.category_id == category_id:
            match = True
            weight = 30
        elif scope == DiscountRule.Scope.DEPARTMENT and department_id and rule.department_id == department_id:
            match = True
            weight = 20
        elif scope == DiscountRule.Scope.STORE_WIDE:
            match = True
            weight = 10

        if match and weight > best_scope_weight:
            best = rule
            best_scope_weight = weight

        # Product-scope is the most specific — can't do better
        if best_scope_weight == 40:
            break

    return best


def apply_discount(price: Decimal, rule: DiscountRule) -> AppliedDiscount:
    """Calculate the discounted price for a given rule."""
    original = int(price)

    if rule.discount_type == DiscountRule.DiscountType.PERCENTAGE:
        pct = float(rule.discount_value)
        discount_amount = int(math.floor(original * pct / 100))
        final = original - discount_amount
        return AppliedDiscount(
            original_price=price,
            discount_price=max(0, final),
            discount_percentage=int(pct),
            discount_amount=discount_amount,
            rule_name=rule.name,
            rule_id=rule.pk,
        )

    # FIXED_AMOUNT
    discount_amount = int(rule.discount_value)
    final = original - discount_amount
    pct = int(round(discount_amount / original * 100)) if original > 0 else 0
    return AppliedDiscount(
        original_price=price,
        discount_price=max(0, final),
        discount_percentage=pct,
        discount_amount=discount_amount,
        rule_name=rule.name,
        rule_id=rule.pk,
    )


def get_product_discount_info(product) -> dict | None:
    """Convenience: get discount info dict ready for serialization.

    Returns None if no discount applies.
    """
    rule = get_active_discount(product)
    if rule is None:
        return None

    price = getattr(product, "price", 0)
    applied = apply_discount(price, rule)

    return {
        "has_discount": True,
        "compare_at_price": int(applied.original_price),
        "discount_price": applied.discount_price,
        "discount_percentage": applied.discount_percentage,
        "discount_amount": applied.discount_amount,
        "discount_label": f"-{applied.discount_percentage}%",
        "rule_name": applied.rule_name,
    }
