"""Backend-owned API contract tests."""

from typing import Any

import pytest
from fastapi import FastAPI

from core_console.openapi import CoreConsoleApp
from core_console.problems import ProblemDetails


def test_openapi_describes_pure_advance_and_recovery_as_additive_contract(app: FastAPI) -> None:
    schema = app.openapi()
    base = "/finance/ledgers/{ledgerId}"
    for method, path, operation_id in [
        ("post", "/advances/preview", "previewFinanceAdvance"),
        ("post", "/advances", "createFinanceAdvance"),
        ("get", "/advances/{advanceId}", "getFinanceAdvance"),
        ("get", "/participants/{participantId}/obligations", "listFinanceParticipantObligations"),
    ]:
        operation = schema["paths"][base + path][method]
        assert operation["operationId"] == operation_id
        assert operation["security"] == []
        for status, response in operation["responses"].items():
            if int(status) >= 400:
                assert set(response["content"]) == {"application/problem+json"}
    create = schema["paths"][base + "/advances"]["post"]
    assert {p["name"] for p in create["parameters"] if p["in"] == "header"} == {
        "Idempotency-Key",
        "Finance-Command-Version",
        "Finance-Submission-Owner",
    }
    command_union = create["requestBody"]["content"]["application/json"]["schema"]
    command, shared_command = command_union["anyOf"]
    assert command["additionalProperties"] is False
    assert "previewToken" in command["required"]
    assert command["properties"]["amount"]["additionalProperties"] is False
    assert shared_command["additionalProperties"] is False
    assert "participantShares" in shared_command["required"]
    assert "previewToken" in shared_command["required"]
    assert shared_command["properties"]["participantShares"]["minItems"] == 1
    share = shared_command["properties"]["participantShares"]["items"]
    assert share["additionalProperties"] is False
    assert set(share["required"]) == {"participantId", "amount"}
    assert share["properties"]["amount"]["additionalProperties"] is False
    assert schema["components"]["schemas"]["AdvanceCreatedReceipt"]["properties"]["commandVersion"][
        "enum"
    ] == ["1", "2"]
    # Other commands keep their closed version 1 evidence meanings.
    assert (
        schema["components"]["schemas"]["AccountCreatedReceipt"]["properties"]["commandVersion"][
            "const"
        ]
        == "1"
    )
    receipt = schema["components"]["schemas"]["SubmissionReceipt"]
    assert "createFinanceAdvance" in receipt["discriminator"]["mapping"]


def test_openapi_preserves_frontend_hello_contract(app: FastAPI) -> None:
    schema = app.openapi()
    operation = schema["paths"]["/helloWorld"]["get"]
    hello_schema = schema["components"]["schemas"]["HelloWorldResponse"]
    problem_schema = schema["components"]["schemas"]["ProblemDetails"]

    assert schema["openapi"] == "3.1.1"
    assert schema["servers"] == [
        {
            "url": "/api",
            "description": "Same-origin API gateway",
        }
    ]
    assert "/api/helloWorld" not in schema["paths"]
    assert "/health/live" not in schema["paths"]
    assert operation["operationId"] == "getHelloWorld"
    assert operation["security"] == []
    assert set(operation["responses"]) == {"200", "500"}
    assert (
        operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        == "#/components/schemas/HelloWorldResponse"
    )
    assert set(operation["responses"]["500"]["content"]) == {"application/problem+json"}
    assert hello_schema["additionalProperties"] is False
    assert hello_schema["required"] == ["message"]
    assert hello_schema["properties"]["message"]["minLength"] == 1
    assert hello_schema["properties"]["message"]["examples"] == ["Hello, world!"]
    assert problem_schema["additionalProperties"] is True
    assert set(problem_schema["required"]) == {"type", "title", "status"}

    operation_ids = [
        operation["operationId"]
        for path_item in schema["paths"].values()
        for operation in path_item.values()
        if "operationId" in operation
    ]
    assert len(operation_ids) == len(set(operation_ids))


def test_openapi_describes_current_user_contract(app: FastAPI) -> None:
    schema = app.openapi()
    operation = schema["paths"]["/me"]["get"]
    me_schema = schema["components"]["schemas"]["MeResponse"]

    assert operation["operationId"] == "getCurrentUser"
    assert operation["security"] == []
    assert set(operation["responses"]) == {"200", "403", "500", "503"}
    assert (
        operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        == "#/components/schemas/MeResponse"
    )
    for status in ("403", "500", "503"):
        content = operation["responses"][status]["content"]
        assert set(content) == {"application/problem+json"}
        assert (
            content["application/problem+json"]["schema"]["$ref"]
            == "#/components/schemas/ProblemDetails"
        )

    assert me_schema["additionalProperties"] is False
    assert set(me_schema["required"]) == {"id", "username", "displayName", "email"}
    assert set(me_schema["properties"]) == {"id", "username", "displayName", "email"}
    assert me_schema["properties"]["id"]["format"] == "uuid"
    for property_name in ("username", "displayName", "email"):
        assert {"type": "null"} in me_schema["properties"][property_name]["anyOf"]


def test_openapi_describes_users_v1_management_contract(app: FastAPI) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    operations = (
        paths["/users"]["get"],
        paths["/users"]["post"],
        paths["/users/{userId}"]["patch"],
        paths["/users/{userId}/deactivate"]["post"],
        paths["/users/{userId}/reactivate"]["post"],
    )

    assert paths["/users"]["get"]["operationId"] == "listUsers"
    assert paths["/users"]["post"]["operationId"] == "createUser"
    assert paths["/users/{userId}"]["patch"]["operationId"] == "updateUser"
    assert paths["/users/{userId}/deactivate"]["post"]["operationId"] == "deactivateUser"
    assert paths["/users/{userId}/reactivate"]["post"]["operationId"] == "reactivateUser"
    assert set(paths["/users"]) == {"get", "post"}
    assert set(paths["/users/{userId}"]) == {"patch"}
    assert "parameters" not in paths["/users"]["get"]

    user_schema = schema["components"]["schemas"]["UserResponse"]
    assert user_schema["additionalProperties"] is False
    assert set(user_schema["required"]) == {
        "id",
        "displayName",
        "username",
        "email",
        "identityIssuer",
        "identitySubject",
        "status",
    }
    assert set(user_schema["properties"]) == set(user_schema["required"])
    assert user_schema["properties"]["status"]["enum"] == ["active", "inactive"]

    create_schema = schema["components"]["schemas"]["CreateUserRequest"]
    assert set(create_schema["properties"]) == {
        "displayName",
        "username",
        "email",
        "identityIssuer",
        "identitySubject",
    }
    assert set(create_schema["required"]) == set(create_schema["properties"])

    update_schema = schema["components"]["schemas"]["UpdateUserRequest"]
    assert set(update_schema["properties"]) == {"displayName", "username", "email"}
    assert "required" not in update_schema

    for operation in operations:
        for status, response in operation["responses"].items():
            if status.startswith("2"):
                continue
            assert set(response["content"]) == {"application/problem+json"}
            assert (
                response["content"]["application/problem+json"]["schema"]["$ref"]
                == "#/components/schemas/ProblemDetails"
            )


def test_openapi_describes_finance_currency_and_ledger_contract(app: FastAPI) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    operations = (
        paths["/finance/currencies"]["get"],
        paths["/finance/ledgers"]["get"],
        paths["/finance/ledgers"]["post"],
        paths["/finance/ledgers/{ledgerId}"]["patch"],
    )

    assert paths["/finance/currencies"]["get"]["operationId"] == "listFinanceCurrencies"
    assert paths["/finance/ledgers"]["get"]["operationId"] == "listFinanceLedgers"
    assert paths["/finance/ledgers"]["post"]["operationId"] == "createFinanceLedger"
    assert paths["/finance/ledgers/{ledgerId}"]["patch"]["operationId"] == "updateFinanceLedger"
    assert set(paths["/finance/currencies"]) == {"get"}
    assert set(paths["/finance/ledgers"]) == {"get", "post"}
    assert set(paths["/finance/ledgers/{ledgerId}"]) == {"patch"}

    currency_schema = schema["components"]["schemas"]["CurrencyResponse"]
    assert currency_schema["additionalProperties"] is False
    assert set(currency_schema["required"]) == {"code", "minorUnit"}
    assert set(currency_schema["properties"]) == {"code", "minorUnit"}

    ledger_schema = schema["components"]["schemas"]["LedgerResponse"]
    assert ledger_schema["additionalProperties"] is False
    assert set(ledger_schema["required"]) == {"id", "name"}
    assert set(ledger_schema["properties"]) == {"id", "name"}

    create_schema = paths["/finance/ledgers"]["post"]["requestBody"]["content"]["application/json"][
        "schema"
    ]
    update_schema = schema["components"]["schemas"]["UpdateLedgerRequest"]
    assert create_schema["additionalProperties"] is False
    assert update_schema["additionalProperties"] is False
    assert set(create_schema["properties"]) == {"name"}
    assert create_schema["required"] == ["name"]
    assert set(update_schema["properties"]) == {"name"}
    assert "required" not in update_schema

    for operation in operations:
        assert operation["security"] == []
        for status, response in operation["responses"].items():
            if status.startswith("2"):
                continue
            assert set(response["content"]) == {"application/problem+json"}
            expected_ref = (
                {"409": "LedgerConflictResponse", "422": "LedgerValidationResponse"}.get(
                    status, "ProblemDetails"
                )
                if operation["operationId"] == "createFinanceLedger"
                else "ProblemDetails"
            )
            assert (
                response["content"]["application/problem+json"]["schema"]["$ref"]
                == f"#/components/schemas/{expected_ref}"
            )


def test_openapi_describes_finance_account_lifecycle_contract(app: FastAPI) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    collection_path = paths["/finance/ledgers/{ledgerId}/accounts"]
    account_path = paths["/finance/ledgers/{ledgerId}/accounts/{accountId}"]
    archive_path = paths["/finance/ledgers/{ledgerId}/accounts/{accountId}/archive"]
    unarchive_path = paths["/finance/ledgers/{ledgerId}/accounts/{accountId}/unarchive"]
    operations = (
        collection_path["get"],
        collection_path["post"],
        account_path["patch"],
        archive_path["post"],
        unarchive_path["post"],
    )

    assert collection_path["get"]["operationId"] == "listFinanceAccounts"
    assert collection_path["post"]["operationId"] == "createFinanceAccount"
    assert account_path["patch"]["operationId"] == "updateFinanceAccount"
    assert archive_path["post"]["operationId"] == "archiveFinanceAccount"
    assert unarchive_path["post"]["operationId"] == "unarchiveFinanceAccount"
    for lifecycle_operation in (archive_path["post"], unarchive_path["post"]):
        assert "409" in lifecycle_operation["responses"]
        assert (
            "finance_linked_record_protected"
            in lifecycle_operation["responses"]["409"]["description"]
        )
    assert set(collection_path) == {"get", "post"}
    assert set(account_path) == {"patch"}
    assert set(archive_path) == {"post"}
    assert set(unarchive_path) == {"post"}

    account_schema = schema["components"]["schemas"]["AccountResponse"]
    assert account_schema["additionalProperties"] is False
    assert set(account_schema["properties"]) == {
        "id",
        "name",
        "nature",
        "currency",
        "openingBalance",
        "trackingStartDate",
        "currentBalance",
        "status",
    }
    assert set(account_schema["required"]) == set(account_schema["properties"])
    assert account_schema["properties"]["nature"]["enum"] == ["asset", "liability"]
    assert account_schema["properties"]["status"]["enum"] == ["active", "archived"]

    money_request_schema = schema["components"]["schemas"]["MoneyRequest"]
    money_response_schema = schema["components"]["schemas"]["MoneyResponse"]
    currency_code_schema = schema["components"]["schemas"]["CurrencyCode"]
    assert currency_code_schema["enum"] == ["CNY", "JPY", "USD"]
    assert currency_code_schema["type"] == "string"
    for money_schema in (money_request_schema, money_response_schema):
        assert money_schema["additionalProperties"] is False
        assert set(money_schema["properties"]) == {"amount", "currency"}
        assert set(money_schema["required"]) == {"amount", "currency"}
        assert money_schema["properties"]["amount"]["type"] == "string"
        assert money_schema["properties"]["currency"]["$ref"] == (
            "#/components/schemas/CurrencyCode"
        )
    amount_schema = money_request_schema["properties"]["amount"]
    assert amount_schema["description"] == (
        "Plain base-10 decimal string. After sign and insignificant leading zeros are "
        "normalized, a non-zero value may have at most 131,072 integer digits; currency "
        "minor-unit precision applies separately. Values outside this durable PostgreSQL "
        "numeric range return 422 validation_error."
    )
    assert not {"maximum", "maxLength", "pattern"} & amount_schema.keys()

    create_schema = collection_path["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert set(create_schema["properties"]) == {
        "name",
        "nature",
        "currency",
        "openingBalance",
        "trackingStartDate",
    }
    assert set(create_schema["required"]) == set(create_schema["properties"])

    update_schema = schema["components"]["schemas"]["UpdateAccountRequest"]
    assert set(update_schema["properties"]) == {
        "name",
        "openingBalance",
        "trackingStartDate",
    }
    assert "required" not in update_schema

    patch_operation = account_path["patch"]
    assert patch_operation["requestBody"]["required"] is True
    assert patch_operation["requestBody"]["content"]["application/json"]["schema"] == {
        "anyOf": [
            {"$ref": "#/components/schemas/UpdateAccountRequest"},
            {"$ref": "#/components/schemas/CorrectAccountSemanticsRequest"},
        ],
        "title": "Request",
    }
    correction_schema = schema["components"]["schemas"]["CorrectAccountSemanticsRequest"]
    assert correction_schema["additionalProperties"] is False
    assert set(correction_schema["properties"]) == {"nature", "currency"}
    assert "required" not in correction_schema
    assert correction_schema["anyOf"] == [
        {"required": ["nature"]},
        {"required": ["currency"]},
    ]
    assert correction_schema["properties"]["nature"]["enum"] == ["asset", "liability"]
    assert correction_schema["properties"]["currency"] == {
        "$ref": "#/components/schemas/CurrencyCode"
    }
    assert "409" in patch_operation["responses"]

    for operation in operations:
        assert operation["security"] == []
        assert {
            parameter["name"] for parameter in operation["parameters"] if parameter["in"] == "path"
        } <= {
            "ledgerId",
            "accountId",
        }
        for status, response in operation["responses"].items():
            if status.startswith("2"):
                continue
            assert set(response["content"]) == {"application/problem+json"}
            if operation is collection_path["post"]:
                continue
            assert (
                response["content"]["application/problem+json"]["schema"]["$ref"]
                == "#/components/schemas/ProblemDetails"
            )


def test_openapi_describes_finance_category_lifecycle_contract(app: FastAPI) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    collection_path = paths["/finance/ledgers/{ledgerId}/categories"]
    category_path = paths["/finance/ledgers/{ledgerId}/categories/{categoryId}"]
    archive_path = paths["/finance/ledgers/{ledgerId}/categories/{categoryId}/archive"]
    unarchive_path = paths["/finance/ledgers/{ledgerId}/categories/{categoryId}/unarchive"]
    operations = (
        collection_path["get"],
        collection_path["post"],
        category_path["patch"],
        archive_path["post"],
        unarchive_path["post"],
    )

    assert collection_path["get"]["operationId"] == "listFinanceCategories"
    assert collection_path["post"]["operationId"] == "createFinanceCategory"
    assert category_path["patch"]["operationId"] == "updateFinanceCategory"
    assert archive_path["post"]["operationId"] == "archiveFinanceCategory"
    assert unarchive_path["post"]["operationId"] == "unarchiveFinanceCategory"
    assert set(collection_path) == {"get", "post"}
    assert set(category_path) == {"patch"}
    assert set(archive_path) == {"post"}
    assert set(unarchive_path) == {"post"}

    category_schema = schema["components"]["schemas"]["CategoryResponse"]
    assert category_schema["additionalProperties"] is False
    assert set(category_schema["properties"]) == {"id", "name", "status"}
    assert set(category_schema["required"]) == set(category_schema["properties"])
    assert category_schema["properties"]["status"]["enum"] == ["active", "archived"]

    create_schema = collection_path["post"]["requestBody"]["content"]["application/json"]["schema"]
    update_schema = schema["components"]["schemas"]["UpdateCategoryRequest"]
    assert create_schema["additionalProperties"] is False
    assert update_schema["additionalProperties"] is False
    assert set(create_schema["properties"]) == {"name"}
    assert create_schema["required"] == ["name"]
    assert set(update_schema["properties"]) == {"name"}
    assert "required" not in update_schema

    for operation in operations:
        assert operation["security"] == []
        assert {
            parameter["name"] for parameter in operation["parameters"] if parameter["in"] == "path"
        } <= {
            "ledgerId",
            "categoryId",
        }
        for status, response in operation["responses"].items():
            if status.startswith("2"):
                continue
            assert set(response["content"]) == {"application/problem+json"}
            if operation is collection_path["post"]:
                continue
            assert (
                response["content"]["application/problem+json"]["schema"]["$ref"]
                == "#/components/schemas/ProblemDetails"
            )


def test_openapi_describes_transaction_create_detail_replace_and_delete_contract(
    app: FastAPI,
) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    collection_path = paths["/finance/ledgers/{ledgerId}/transactions"]
    detail_path = paths["/finance/ledgers/{ledgerId}/transactions/{transactionId}"]
    create_operation = collection_path["post"]
    detail_operation = detail_path["get"]
    replace_operation = detail_path["put"]
    delete_operation = detail_path["delete"]

    assert set(collection_path) == {"get", "post"}
    assert set(detail_path) == {"get", "put", "delete"}
    assert create_operation["operationId"] == "createFinanceTransaction"
    assert detail_operation["operationId"] == "getFinanceTransaction"
    assert replace_operation["operationId"] == "replaceFinanceTransaction"
    assert delete_operation["operationId"] == "deleteFinanceTransaction"
    assert create_operation["security"] == []
    assert detail_operation["security"] == []
    assert replace_operation["security"] == []
    assert delete_operation["security"] == []

    request_union = create_operation["requestBody"]["content"]["application/json"]["schema"]
    assert request_union["discriminator"] == {"propertyName": "kind"}
    assert [branch["properties"]["kind"]["const"] for branch in request_union["oneOf"]] == [
        "income",
        "expense",
        "internalTransfer",
    ]
    for branch in request_union["oneOf"]:
        assert branch["additionalProperties"] is False
        assert branch["properties"]["transactionDate"]["format"] == "date"
    replacement_union = replace_operation["requestBody"]["content"]["application/json"]["schema"]
    assert replacement_union["discriminator"] == {
        "propertyName": "kind",
        "mapping": {
            "income": "#/components/schemas/ReplaceIncomeTransactionRequest",
            "expense": "#/components/schemas/ReplaceExpenseTransactionRequest",
            "internalTransfer": ("#/components/schemas/ReplaceInternalTransferTransactionRequest"),
        },
    }
    assert replacement_union["oneOf"] == [
        {"$ref": "#/components/schemas/ReplaceIncomeTransactionRequest"},
        {"$ref": "#/components/schemas/ReplaceExpenseTransactionRequest"},
        {"$ref": "#/components/schemas/ReplaceInternalTransferTransactionRequest"},
    ]

    transaction_union = schema["components"]["schemas"]["FinanceTransactionResponse"]
    assert transaction_union["discriminator"]["propertyName"] == "kind"
    assert set(transaction_union["discriminator"]["mapping"]) == {
        "income",
        "expense",
        "internalTransfer",
        "balanceAdjustment",
    }
    assert transaction_union["oneOf"] == [
        {"$ref": "#/components/schemas/IncomeTransactionResponse"},
        {"$ref": "#/components/schemas/ExpenseTransactionResponse"},
        {"$ref": "#/components/schemas/InternalTransferTransactionResponse"},
        {"$ref": "#/components/schemas/BalanceAdjustmentTransactionResponse"},
    ]
    expected_transaction_fields = {
        "id",
        "ledgerId",
        "kind",
        "transactionDate",
        "note",
        "account",
        "economicAmount",
        "categoryAllocations",
    }
    expected_request_fields = {
        "kind",
        "accountId",
        "transactionDate",
        "economicAmount",
        "categoryAllocations",
        "note",
    }
    for kind in ("Income", "Expense"):
        request_schema = request_union["oneOf"][0 if kind == "Income" else 1]
        replacement_schema = schema["components"]["schemas"][f"Replace{kind}TransactionRequest"]
        response_schema = schema["components"]["schemas"][f"{kind}TransactionResponse"]
        assert request_schema["additionalProperties"] is False
        assert replacement_schema["additionalProperties"] is False
        assert response_schema["additionalProperties"] is False
        assert set(request_schema["properties"]) == expected_request_fields
        assert set(replacement_schema["properties"]) == expected_request_fields
        assert set(response_schema["properties"]) == expected_transaction_fields
        allocation_array = request_schema["properties"]["categoryAllocations"]
        assert allocation_array["minItems"] == 1
        assert allocation_array["maxItems"] == 1
        response_allocations = response_schema["properties"]["categoryAllocations"]
        assert response_allocations["minItems"] == 1
        assert response_allocations["maxItems"] == 1
        assert request_schema["properties"]["note"]["maxLength"] == 500
        assert response_schema["properties"]["note"]["anyOf"][0]["maxLength"] == 500

    transfer_request = request_union["oneOf"][2]
    transfer_replacement = schema["components"]["schemas"][
        "ReplaceInternalTransferTransactionRequest"
    ]
    transfer_response = schema["components"]["schemas"]["InternalTransferTransactionResponse"]
    assert transfer_request["additionalProperties"] is False
    assert set(transfer_request["properties"]) == {
        "kind",
        "sourceAccountId",
        "destinationAccountId",
        "amount",
        "transactionDate",
        "note",
    }
    assert transfer_replacement["additionalProperties"] is False
    assert set(transfer_replacement["properties"]) == set(transfer_request["properties"])
    assert set(transfer_replacement["required"]) == set(transfer_request["required"])
    assert transfer_response["additionalProperties"] is False
    assert set(transfer_response["properties"]) == {
        "id",
        "ledgerId",
        "kind",
        "transactionDate",
        "note",
        "sourceAccount",
        "sourceAmount",
        "destinationAccount",
        "destinationAmount",
    }

    for operation in (create_operation, detail_operation, replace_operation):
        for status, response in operation["responses"].items():
            if status.startswith("2"):
                assert response["content"]["application/json"]["schema"] == {
                    "$ref": (
                        "#/components/schemas/TransactionCreatedReceipt"
                        if operation is create_operation
                        else "#/components/schemas/FinanceTransactionResponse"
                    )
                }
                continue
            assert set(response["content"]) == {"application/problem+json"}
            if operation is not create_operation:
                assert (
                    response["content"]["application/problem+json"]["schema"]["$ref"]
                    == "#/components/schemas/ProblemDetails"
                )
    assert delete_operation["responses"]["204"] == {"description": "Successful Response"}
    assert "409" in delete_operation["responses"]
    assert "finance_linked_record_protected" in delete_operation["responses"]["409"]["description"]
    for status, response in delete_operation["responses"].items():
        if status == "204":
            continue
        assert set(response["content"]) == {"application/problem+json"}
        assert (
            response["content"]["application/problem+json"]["schema"]["$ref"]
            == "#/components/schemas/ProblemDetails"
        )


def test_openapi_describes_deterministic_transaction_history_contract(app: FastAPI) -> None:
    schema = app.openapi()
    operation = schema["paths"]["/finance/ledgers/{ledgerId}/transactions"]["get"]

    assert operation["operationId"] == "listFinanceTransactions"
    assert operation["security"] == []
    assert set(operation["responses"]) == {"200", "403", "404", "422", "500", "503"}
    parameters = {(item["name"], item["in"]): item for item in operation["parameters"]}
    assert set(parameters) == {
        ("ledgerId", "path"),
        ("fromDate", "query"),
        ("toDate", "query"),
        ("accountId", "query"),
        ("kind", "query"),
        ("categoryId", "query"),
        ("uncategorized", "query"),
        ("cursor", "query"),
        ("pageSize", "query"),
    }
    assert parameters[("pageSize", "query")]["schema"] == {
        "type": "integer",
        "maximum": 100,
        "minimum": 1,
        "default": 50,
        "title": "Pagesize",
    }
    kind_schema = parameters[("kind", "query")]["schema"]["anyOf"][0]
    assert kind_schema["enum"] == [
        "income",
        "expense",
        "internalTransfer",
        "balanceAdjustment",
    ]
    assert schema["components"]["schemas"]["ActiveUncategorized"] == {
        "type": "boolean",
        "const": True,
    }
    page_schema = schema["components"]["schemas"]["TransactionHistoryPageResponse"]
    assert page_schema["additionalProperties"] is False
    assert set(page_schema["required"]) == {"items", "nextCursor"}
    assert page_schema["properties"]["items"]["items"] == {
        "$ref": "#/components/schemas/FinanceTransactionResponse"
    }
    for status, response in operation["responses"].items():
        if status == "200":
            assert response["content"]["application/json"]["schema"] == {
                "$ref": "#/components/schemas/TransactionHistoryPageResponse"
            }
        else:
            assert response["content"]["application/problem+json"]["schema"] == {
                "$ref": "#/components/schemas/ProblemDetails"
            }


def test_openapi_describes_calendar_first_finance_overview_contract(app: FastAPI) -> None:
    schema = app.openapi()
    operation = schema["paths"]["/finance/ledgers/{ledgerId}/overview"]["get"]

    assert operation["operationId"] == "getFinanceOverview"
    assert operation["security"] == []
    assert set(operation["responses"]) == {"200", "403", "404", "422", "500", "503"}
    parameters = {(item["name"], item["in"]): item for item in operation["parameters"]}
    assert set(parameters) == {("ledgerId", "path"), ("month", "query")}
    assert parameters[("month", "query")]["required"] is True
    assert parameters[("month", "query")]["schema"] == {
        "$ref": "#/components/schemas/FinanceOverviewMonth"
    }
    assert schema["components"]["schemas"]["FinanceOverviewMonth"] == {
        "type": "string",
        "pattern": "^[0-9]{4}-(0[1-9]|1[0-2])$",
    }

    overview = schema["components"]["schemas"]["FinanceOverviewResponse"]
    assert overview["additionalProperties"] is False
    assert set(overview["required"]) == {
        "ledger",
        "month",
        "accounts",
        "financialPositionByCurrency",
        "monthSummaryByCurrency",
        "days",
    }
    assert set(overview["properties"]) == set(overview["required"])
    assert overview["properties"]["accounts"]["items"] == {
        "$ref": "#/components/schemas/AccountResponse"
    }

    position = schema["components"]["schemas"]["FinancialPositionByCurrencyResponse"]
    summary = schema["components"]["schemas"]["IncomeExpenseByCurrencyResponse"]
    day = schema["components"]["schemas"]["FinanceOverviewDayResponse"]
    activity = schema["components"]["schemas"]["DayActivityByCurrencyResponse"]
    counts = schema["components"]["schemas"]["TransactionCountByKindResponse"]
    for component in (position, summary, day, activity, counts):
        assert component["additionalProperties"] is False
        assert set(component["required"]) == set(component["properties"])
    assert set(position["properties"]) == {
        "currency",
        "assetTotal",
        "liabilityTotal",
        "netPosition",
    }
    assert set(summary["properties"]) == {"currency", "income", "expense", "net"}
    assert set(day["properties"]) == {
        "date",
        "transactionCount",
        "transactionCountByKind",
        "activityByCurrency",
    }
    assert set(activity["properties"]) == {
        "currency",
        "income",
        "expense",
        "net",
        "transactionCount",
    }
    assert set(counts["properties"]) == {
        "income",
        "expense",
        "internalTransfer",
        "balanceAdjustment",
    }
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/FinanceOverviewResponse"
    }
    for status, response in operation["responses"].items():
        if status == "200":
            continue
        assert response["content"]["application/problem+json"]["schema"] == {
            "$ref": "#/components/schemas/ProblemDetails"
        }


def test_openapi_describes_balance_adjustment_context_and_command_contract(
    app: FastAPI,
) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    context = paths["/finance/ledgers/{ledgerId}/accounts/{accountId}/balance-adjustment-context"][
        "get"
    ]
    create = paths["/finance/ledgers/{ledgerId}/balance-adjustments"]["post"]
    replace = paths["/finance/ledgers/{ledgerId}/balance-adjustments/{transactionId}"]["put"]

    assert context["operationId"] == "getBalanceAdjustmentContext"
    assert create["operationId"] == "createBalanceAdjustment"
    assert replace["operationId"] == "replaceBalanceAdjustment"
    assert context["security"] == []
    assert create["security"] == []
    assert replace["security"] == []
    assert [(item["name"], item["in"], item["required"]) for item in context["parameters"]] == [
        ("ledgerId", "path", True),
        ("accountId", "path", True),
        ("transactionDate", "query", True),
        ("replacingTransactionId", "query", False),
    ]
    context_schema = schema["components"]["schemas"]["BalanceAdjustmentContextResponse"]
    assert context_schema["additionalProperties"] is False
    assert set(context_schema["properties"]) == {
        "account",
        "transactionDate",
        "derivedComparisonBalance",
        "accountNature",
    }
    request_schema = create["requestBody"]["content"]["application/json"]["schema"]
    assert request_schema["additionalProperties"] is False
    assert set(request_schema["properties"]) == {
        "accountId",
        "transactionDate",
        "expectedDerivedBalance",
        "expectedAccountNature",
        "targetBalance",
        "note",
    }
    assert set(request_schema["required"]) == {
        "accountId",
        "transactionDate",
        "expectedDerivedBalance",
        "expectedAccountNature",
        "targetBalance",
    }
    replacement_request_schema = schema["components"]["schemas"]["ReplaceBalanceAdjustmentRequest"]
    assert replacement_request_schema["additionalProperties"] is False
    assert set(replacement_request_schema["properties"]) == set(request_schema["properties"])
    assert set(replacement_request_schema["required"]) == set(request_schema["required"])
    transaction_schema = schema["components"]["schemas"]["BalanceAdjustmentTransactionResponse"]
    assert transaction_schema["additionalProperties"] is False
    assert set(transaction_schema["properties"]) == {
        "id",
        "ledgerId",
        "kind",
        "transactionDate",
        "note",
        "account",
        "correctionDelta",
    }
    replacement_result_schema = schema["components"]["schemas"][
        "ReplaceBalanceAdjustmentResultResponse"
    ]
    assert replacement_result_schema["discriminator"] == {
        "propertyName": "outcome",
        "mapping": {
            "updated": "#/components/schemas/BalanceAdjustmentUpdatedResultResponse",
            "removed": "#/components/schemas/BalanceAdjustmentRemovedResultResponse",
        },
    }
    assert replacement_result_schema["oneOf"] == [
        {"$ref": "#/components/schemas/BalanceAdjustmentUpdatedResultResponse"},
        {"$ref": "#/components/schemas/BalanceAdjustmentRemovedResultResponse"},
    ]
    updated_result = schema["components"]["schemas"]["BalanceAdjustmentUpdatedResultResponse"]
    removed_result = schema["components"]["schemas"]["BalanceAdjustmentRemovedResultResponse"]
    assert updated_result["required"] == ["outcome", "transaction"]
    assert removed_result["required"] == ["outcome", "transaction"]
    assert updated_result["properties"]["transaction"] == {
        "$ref": "#/components/schemas/BalanceAdjustmentTransactionResponse"
    }
    assert removed_result["properties"]["transaction"]["type"] == "null"
    assert context["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/BalanceAdjustmentContextResponse"
    }
    assert create["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AdjustmentSuccessReceipt"
    }
    assert replace["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ReplaceBalanceAdjustmentResultResponse"
    }
    assert [(item["name"], item["in"], item["required"]) for item in replace["parameters"]] == [
        ("ledgerId", "path", True),
        ("transactionId", "path", True),
    ]
    for operation in (context, create, replace):
        for status, response in operation["responses"].items():
            if status.startswith("2"):
                continue
            assert set(response["content"]) == {"application/problem+json"}
            expected = (
                {
                    "404": "AdjustmentNotFoundResponse",
                    "409": "AdjustmentConflictResponse",
                    "422": "AdjustmentValidationResponse",
                }.get(status, "ProblemDetails")
                if operation is create
                else "ProblemDetails"
            )
            assert (
                response["content"]["application/problem+json"]["schema"]["$ref"]
                == f"#/components/schemas/{expected}"
            )


def test_openapi_describes_private_ledger_participant_contract(app: FastAPI) -> None:
    schema = app.openapi()
    paths = schema["paths"]
    base = "/finance/ledgers/{ledgerId}/participants"
    detail = f"{base}/{{participantId}}"
    expected = [
        (base, "post", "createFinanceParticipant", "201"),
        (base, "get", "listFinanceParticipants", "200"),
        (detail, "get", "getFinanceParticipant", "200"),
        (detail, "patch", "renameFinanceParticipant", "200"),
        (f"{detail}/archive", "post", "archiveFinanceParticipant", "200"),
    ]
    assert set(paths[detail]) == {"get", "patch"}
    assert f"{detail}/unarchive" not in paths
    for path, method, operation_id, success in expected:
        operation = paths[path][method]
        assert operation["operationId"] == operation_id
        assert operation["security"] == []
        assert set(operation["responses"]) == {success, "403", "404", "422", "500", "503"}
        assert all(parameter["in"] == "path" for parameter in operation["parameters"])
        for status, response in operation["responses"].items():
            if status != success:
                assert set(response["content"]) == {"application/problem+json"}
                assert response["content"]["application/problem+json"]["schema"] == {
                    "$ref": "#/components/schemas/ProblemDetails"
                }
        result_schema = operation["responses"][success]["content"]["application/json"]["schema"]
        if operation_id == "listFinanceParticipants":
            assert result_schema["type"] == "array"
            result_schema = result_schema["items"]
        assert result_schema == {"$ref": "#/components/schemas/ParticipantResponse"}
    participant = schema["components"]["schemas"]["ParticipantResponse"]
    assert participant["additionalProperties"] is False
    assert set(participant["properties"]) == {"id", "ledgerId", "name", "status"}
    assert set(participant["required"]) == {"id", "ledgerId", "name", "status"}
    assert participant["properties"]["status"]["enum"] == ["active", "archived"]
    request = schema["components"]["schemas"]["ParticipantNameRequest"]
    assert request["additionalProperties"] is False
    assert set(request["properties"]) == {"name"}
    assert request["required"] == ["name"]
    assert request["properties"]["name"]["minLength"] == 1
    assert request["properties"]["name"]["maxLength"] == 100


def test_openapi_converts_problem_details_for_any_operation(app: FastAPI) -> None:
    @app.get(
        "/api/__test_problem",
        include_in_schema=True,
        responses={
            418: {
                "model": ProblemDetails,
                "description": "A test problem occurred.",
            }
        },
    )
    async def problem_for_test() -> None:
        pass

    schema = app.openapi()
    content = schema["paths"]["/__test_problem"]["get"]["responses"]["418"]["content"]

    assert set(content) == {"application/problem+json"}
    assert (
        content["application/problem+json"]["schema"]["$ref"]
        == "#/components/schemas/ProblemDetails"
    )


def test_openapi_normalization_ignores_path_item_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def problem_response() -> dict[str, Any]:
        return {
            "description": "A problem occurred.",
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/ProblemDetails"},
                }
            },
        }

    def generated_schema(**_: object) -> dict[str, Any]:
        return {
            "paths": {
                "/api/test": {
                    "get": {
                        "operationId": "getTest",
                        "responses": {"503": problem_response()},
                    },
                    "parameters": [{"name": "request-id", "in": "header"}],
                    "summary": "Path summary",
                    "description": "Path description",
                    "servers": [{"url": "https://example.test"}],
                    "x-metadata": {
                        "responses": {"503": problem_response()},
                    },
                }
            }
        }

    monkeypatch.setattr("core_console.openapi.get_openapi", generated_schema)
    schema = CoreConsoleApp().openapi()
    path_item = schema["paths"]["/test"]

    operation_content = path_item["get"]["responses"]["503"]["content"]
    extension_content = path_item["x-metadata"]["responses"]["503"]["content"]
    assert set(operation_content) == {"application/problem+json"}
    assert set(extension_content) == {"application/json"}
    assert path_item["parameters"] == [{"name": "request-id", "in": "header"}]
    assert path_item["summary"] == "Path summary"
    assert path_item["description"] == "Path description"
    assert path_item["servers"] == [{"url": "https://example.test"}]


def test_combined_settlement_contract_retains_typed_stages_and_versioned_recovery(
    app: FastAPI,
) -> None:
    schema = app.openapi()
    base = "/finance/ledgers/{ledgerId}"
    for path in ("/settlements/preview", "/settlements"):
        command_union = schema["paths"][base + path]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]["anyOf"]
        combined = next(
            branch
            for branch in command_union
            if branch.get("properties", {}).get("kind", {}).get("const") == "combined"
        )
        assert combined["additionalProperties"] is False
        assert combined["properties"]["forgivenessAmount"]["additionalProperties"] is False
        assert {
            "kind",
            "selectedObligationIds",
            "receivingAccountId",
            "amount",
            "forgivenessAmount",
            "reason",
        } <= set(combined["required"])
        assert ("previewToken" in combined["required"]) == (path == "/settlements")
        assert "excessDisposition" not in combined["properties"]
    for name in ("CombinedSettlementPreview", "CombinedSettlementResponse"):
        properties = schema["components"]["schemas"][name]["properties"]
        assert properties["kind"]["const"] == "combined"
        allocation_refs = properties["allocations"]["items"]["anyOf"]
        assert {branch["$ref"].rsplit("/", 1)[1] for branch in allocation_refs} == {
            "CombinedCashAllocationResponse",
            "ForgivenessAllocationResponse",
        }
    for name in (
        "SettlementCreatedReceipt",
        "SettlementRejectedReceipt",
        "SettlementSubmissionReceipt",
        "SettlementSubmissionUnfinished",
        "SettlementCommandValidationRejection",
    ):
        assert schema["components"]["schemas"][name]["properties"]["commandVersion"]["enum"] == [
            "1",
            "2",
            "3",
            "4",
            "5",
            "6",
            "7",
            "8",
        ]
    for path, method, status in (
        ("/settlements/preview", "post", "200"),
        ("/settlements/{settlementId}", "get", "200"),
    ):
        response = schema["paths"][base + path][method]["responses"][status]["content"][
            "application/json"
        ]["schema"]
        if "items" in response:
            response = response["items"]
        if "$ref" in response:
            response = schema["components"]["schemas"][response["$ref"].rsplit("/", 1)[1]]
        assert any("CombinedSettlement" in branch.get("$ref", "") for branch in response["anyOf"])


def test_participant_settlement_history_exposes_summaries_and_keeps_detail(app: FastAPI) -> None:
    schema = app.openapi()
    base = "/finance/ledgers/{ledgerId}"
    history = schema["paths"][f"{base}/participants/{{participantId}}/settlements"]["get"]
    assert history["operationId"] == "listFinanceParticipantSettlements"
    assert history["responses"]["200"]["content"]["application/json"]["schema"]["items"] == {
        "$ref": "#/components/schemas/SettlementHistorySummary"
    }
    assert set(schema["components"]["schemas"]["SettlementHistorySummary"]["properties"]) == {
        "id",
        "ledgerId",
        "participantId",
        "kind",
        "transactionDate",
        "confirmationOrder",
        "cancelled",
        "amount",
        "originalCreditApplied",
        "forgivenessAmount",
    }
    detail = schema["paths"][f"{base}/settlements/{{settlementId}}"]["get"]
    assert detail["operationId"] == "getFinanceSettlement"
    assert "allocations" in schema["components"]["schemas"]["CreditApplicationResponse"]["required"]


def test_credit_application_contract_exposes_closed_intent_provenance_and_v7_recovery(
    app: FastAPI,
) -> None:
    schema = app.openapi()
    base = "/finance/ledgers/{ledgerId}"
    for path in ("/settlements/preview", "/settlements"):
        branches = schema["paths"][base + path]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]["anyOf"]
        command = next(
            branch
            for branch in branches
            if branch.get("properties", {}).get("kind", {}).get("const") == "creditApplication"
        )
        assert command["additionalProperties"] is False
        assert set(command["properties"]) == {
            "kind",
            "participantId",
            "selectedObligationIds",
            "transactionDate",
            "amount",
            "note",
        } | ({"previewToken"} if path == "/settlements" else set())
        assert command["properties"]["amount"]["additionalProperties"] is False
        assert {
            "kind",
            "participantId",
            "selectedObligationIds",
            "transactionDate",
            "amount",
        } <= set(command["required"])
    for name in ("CreditApplicationPreview", "CreditApplicationResponse"):
        properties = schema["components"]["schemas"][name]["properties"]
        assert properties["kind"]["const"] == "creditApplication"
        assert {"allocations", "origins", "amount"} <= set(properties)
        assert not {"receivingAccountId", "receivingBalance", "expense", "income"} & set(properties)
    allocation = schema["components"]["schemas"]["CreditApplicationAllocationResponse"][
        "properties"
    ]
    assert allocation["kind"]["const"] == "creditApplication"
    assert {
        "creditApplied",
        "originSettlementId",
        "obligationId",
        "position",
        "remainingAfter",
    } <= set(allocation)


def test_cash_repayment_contract_is_closed_and_uses_problem_details(app: FastAPI) -> None:
    schema = app.openapi()
    base = "/finance/ledgers/{ledgerId}"
    for method, path, operation_id in [
        ("post", "/settlements/preview", "previewFinanceSettlement"),
        ("post", "/settlements", "createFinanceSettlement"),
        ("get", "/settlements/{settlementId}", "getFinanceSettlement"),
        ("get", "/participants/{participantId}/settlements", "listFinanceParticipantSettlements"),
        ("get", "/participants/{participantId}/credits", "listFinanceParticipantCredits"),
        ("get", "/participants/{participantId}/positions", "getFinanceParticipantPositions"),
    ]:
        operation = schema["paths"][base + path][method]
        assert operation["operationId"] == operation_id
        assert operation["security"] == []
        for status, response in operation["responses"].items():
            if int(status) >= 400:
                assert set(response["content"]) == {"application/problem+json"}
    commands = schema["paths"][base + "/settlements"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]["anyOf"]
    commands = [*commands[:3], *commands[3]["anyOf"], *commands[4:]]
    assert len(commands) == 10
    command, credit_command, income_command = commands[:3]
    for original, selected in zip(commands[:3], commands[3:6], strict=True):
        assert selected["additionalProperties"] is False
        assert set(selected["properties"]) == set(original["properties"]) | {
            "selectedObligationIds"
        }
        assert "selectedObligationIds" in selected["required"]
        assert selected["properties"]["selectedObligationIds"]["minItems"] == 1
    assert command["additionalProperties"] is False
    assert set(command["properties"]) == {
        "participantId",
        "receivingAccountId",
        "transactionDate",
        "amount",
        "note",
        "previewToken",
    }
    assert command["properties"]["amount"]["additionalProperties"] is False
    assert "previewToken" in command["required"]
    assert credit_command["additionalProperties"] is False
    assert set(credit_command["properties"]) == set(command["properties"]) | {"excessDisposition"}
    assert credit_command["properties"]["amount"]["additionalProperties"] is False
    assert "excessDisposition" in credit_command["required"]
    assert "previewToken" in credit_command["required"]
    assert credit_command["properties"]["excessDisposition"]["const"] == "retainCredit"
    receipt = schema["components"]["schemas"]["SettlementCreatedReceipt"]
    assert receipt["properties"]["commandVersion"]["enum"] == [
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
        "7",
        "8",
    ]
    forgiveness = commands[6]
    assert forgiveness["additionalProperties"] is False
    assert forgiveness["properties"]["kind"]["const"] == "forgiveness"
    assert {
        "kind",
        "participantId",
        "selectedObligationIds",
        "transactionDate",
        "amount",
        "reason",
        "previewToken",
    } == set(forgiveness["required"])
    assert "receivingAccountId" not in forgiveness["properties"]
    forgiveness_allocation = schema["components"]["schemas"]["ForgivenessAllocationResponse"]
    assert set(forgiveness_allocation["properties"]) == {
        "kind",
        "position",
        "obligationId",
        "advanceId",
        "sourceDate",
        "forgiven",
        "effectiveForgiven",
        "remainingAfter",
        "effectiveRemainingAfter",
    }
    assert {"effectiveForgiven", "effectiveRemainingAfter"}.isdisjoint(
        forgiveness_allocation["required"]
    )
    for name in ("ForgivenessPreview", "ForgivenessResponse"):
        assert "receivingAccountId" not in schema["components"]["schemas"][name]["properties"]
        assert "receivingBalance" not in schema["components"]["schemas"][name]["properties"]
    assert income_command["additionalProperties"] is False
    assert set(income_command["properties"]) == set(command["properties"]) | {
        "excessDisposition",
        "categoryAllocations",
    }
    assert income_command["properties"]["excessDisposition"]["const"] == "acceptIncome"
    assert {"previewToken", "excessDisposition", "categoryAllocations"} <= set(
        income_command["required"]
    )
    allocation = income_command["properties"]["categoryAllocations"]
    assert allocation["minItems"] == allocation["maxItems"] == 1
    assert allocation["items"]["additionalProperties"] is False
    preview = schema["components"]["schemas"]["IncomeSettlementPreview"]
    assert {
        "acceptedSurplus",
        "categoryAllocations",
        "availableCreditBefore",
        "availableCreditAfter",
    } <= set(preview["required"])
    detail = schema["components"]["schemas"]["IncomeSettlementResponse"]
    assert {"acceptedSurplus", "incomeTransactionId"} <= set(detail["required"])


def test_credit_return_contract_exposes_actual_account_and_origin_provenance(app: FastAPI) -> None:
    schema = app.openapi()
    base = "/finance/ledgers/{ledgerId}"
    for path in ("/settlements/preview", "/settlements"):
        branches = schema["paths"][base + path]["post"]["requestBody"]["content"][
            "application/json"
        ]["schema"]["anyOf"]
        command = next(
            branch
            for branch in branches
            if branch.get("properties", {}).get("kind", {}).get("const") == "creditReturn"
        )
        assert command["additionalProperties"] is False
        assert set(command["properties"]) == {
            "kind",
            "participantId",
            "payingAccountId",
            "transactionDate",
            "amount",
            "note",
        } | ({"previewToken"} if path == "/settlements" else set())
        assert set(command["required"]) == {
            "kind",
            "participantId",
            "payingAccountId",
            "transactionDate",
            "amount",
        } | ({"previewToken"} if path == "/settlements" else set())
        assert command["properties"]["amount"]["additionalProperties"] is False
    for name in ("CreditReturnPreview", "CreditReturnResponse"):
        properties = schema["components"]["schemas"][name]["properties"]
        assert properties["kind"]["const"] == "creditReturn"
        assert {"amount", "origins"} <= set(properties)
        assert not {"receivingAccountId", "allocations", "expense", "income"} & set(properties)
    preview = schema["components"]["schemas"]["CreditReturnPreview"]["properties"]
    assert {
        "payingBalance",
        "payingBalanceAfter",
        "availableCreditBefore",
        "availableCreditAfter",
    } <= set(preview)
    detail = schema["components"]["schemas"]["CreditReturnResponse"]["properties"]
    assert {"payingAccountId", "transactionDate", "confirmationOrder", "transactionIds"} <= set(
        detail
    )
