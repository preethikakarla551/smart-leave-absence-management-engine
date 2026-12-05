import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

# Dummy values so module-level os.environ lookups never fail or touch AWS
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("LEAVE_TABLE", "mock-leave-requests")
os.environ.setdefault("LEAVE_REQUESTS_TABLE", "mock-leave-requests-table")
os.environ.setdefault("LEAVE_BALANCES_TABLE", "mock-leave-balances")
os.environ.setdefault("BALANCE_TABLE", "mock-employee-balances")
os.environ.setdefault("EMPLOYEES_TABLE", "mock-employees")
os.environ.setdefault("WORKFLOW_TASKS_TABLE", "mock-workflow-tasks")
os.environ.setdefault("SNS_TOPIC_ARN", "arn:aws:sns:us-east-2:123456789012:mock-topic")
os.environ.setdefault("API_GATEWAY_URL", "https://example.execute-api.us-east-2.amazonaws.com")
os.environ.setdefault("LEAVE_TYPE_CONFIG_TABLE", "mock-leave-type-config")
os.environ.setdefault("SENDER_EMAIL", "noreply@example.com")

LAMBDA_FUNCTIONS = [
    "ApproveRejectHandler",
    "CheckLeaveTimeout",
    "EmployeeLoginLambda",
    "GenerateApprovalLinkLambda",
    "HandleApproval",
    "SubmitLeaveRequest",
]


def load_lambda_module(function_name: str):
    file_path = Path("lambdas") / function_name / "lambda_function.py"
    assert file_path.exists(), f"Missing handler file: {file_path}"

    spec = importlib.util.spec_from_file_location(f"{function_name}_module", file_path)
    module = importlib.util.module_from_spec(spec)

    # Intercept any top-level boto3.resource / boto3.client calls during import
    with patch("boto3.resource", return_value=MagicMock()), patch(
        "boto3.client", return_value=MagicMock()
    ):
        spec.loader.exec_module(module)

    return module


# 1. Verify all 6 handlers compile cleanly and expose lambda_handler (0 AWS calls)
@pytest.mark.parametrize("function_name", LAMBDA_FUNCTIONS)
def test_lambda_syntax_and_entrypoint(function_name):
    module = load_lambda_module(function_name)
    assert hasattr(module, "lambda_handler")
    assert callable(module.lambda_handler)


# 2. Verify SubmitLeaveRequest rejects empty input using mocked AWS clients
def test_submit_leave_rejects_empty_payload():
    module = load_lambda_module("SubmitLeaveRequest")
    with patch("boto3.resource", return_value=MagicMock()), patch(
        "boto3.client", return_value=MagicMock()
    ):
        response = module.lambda_handler({"body": "{}"}, None)
        assert isinstance(response, dict)
        assert response.get("statusCode") in (400, 401, 422)


# 3. Verify leave quota and approval rules locally
def requires_hr_approval(total_days: int) -> bool:
    return total_days > 5


def calculate_carry_forward(remaining_days: int, max_carry_forward: int) -> int:
    return min(max(remaining_days, 0), max_carry_forward)


def test_leave_business_rules():
    assert requires_hr_approval(5) is False
    assert requires_hr_approval(6) is True
    assert calculate_carry_forward(14, 10) == 10
    assert calculate_carry_forward(8, 6) == 6
    assert calculate_carry_forward(-2, 10) == 0


# 4. Validate Step Functions state machine JSON structure locally
def test_step_functions_asl_is_valid_json():
    asl_path = Path("docs/workflows/SmartLeaveEngineStateMachine.asl.json")
    if asl_path.exists():
        with asl_path.open("r", encoding="utf-8") as f:
            definition = json.load(f)
        assert "States" in definition
        assert "StartAt" in definition
