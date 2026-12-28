package returnguard.policy

# By default, we do NOT allow the return
default allow = false

# Allow if there are no violations
allow {
    count(violations) == 0
}

# Define the rules for violations
violations[msg] {
    input.days_since_order > 30
    msg := "item_outside_return_window"
}

violations[msg] {
    input.fraud_score > 80
    msg := "fraud_score_too_high"
}

violations[msg] {
    contains(lower(input.product_name), "clearance")
    msg := "clearance_items_final_sale"
}
violations[msg] {
    input.amount > 1000
    msg := "high_value_requires_human_review"
}

violations[msg] {
    input.past_return_count >= 2
    input.return_rate >= 0.5
    msg := "excessive_return_rate"
}

is_laptop_or_computer {
    contains(lower(input.product_name), "laptop")
}

is_laptop_or_computer {
    contains(lower(input.product_name), "computer")
}

violations[msg] {
    is_laptop_or_computer
    input.days_since_order > 14
    msg := "laptop_outside_14_day_window"
}