def requires_hr_approval(total_days: int) -> bool:
    return total_days > 5

def calculate_carry_forward(remaining_days: int, max_carry_forward: int) -> int:
    return min(max(remaining_days, 0), max_carry_forward)

def test_hr_approval_required_above_five_days():
    assert requires_hr_approval(5) is False
    assert requires_hr_approval(6) is True

def test_carry_forward_caps():
    assert calculate_carry_forward(14, 10) == 10  # Earned max = 10
    assert calculate_carry_forward(8, 6) == 6     # Sick/Casual max = 6
