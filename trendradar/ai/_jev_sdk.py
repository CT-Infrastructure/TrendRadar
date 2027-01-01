"""One isolated official SDK call. The parent enforces its wall-clock deadline."""

import json
import logging
import sys


def system_one(sdk, payload: dict) -> dict:
    """Translate the public SDK types to a small envelope. Never export raw HTTP data."""
    constructors = {"choice": sdk.Choice, "score": sdk.Score, "noul": sdk.Noul}
    try:
        questions = {
            name: constructors[spec["kind"]](
                instructions=spec["instructions"],
                **({"criteria": spec["criteria"]} if "criteria" in spec else {}),
            )
            for name, spec in payload["questions"].items()
        }
        with sdk.TypeSafeClient(model=payload["model"], retry=sdk.RetryPolicy(max_retries=0),
                                timeout=payload["timeout"]) as client:
            response = client.system_one(state=payload["state"], questions=questions)
        # Only names requested by the caller and the published answer fields cross the boundary.
        answers = {}
        for name, spec in payload["questions"].items():
            answer = response.answers[name]
            kind = spec["kind"]
            if answer.type != kind:
                return {"status": "invalid_response"}
            item = {"kind": kind, "value": getattr(answer, kind)}
            if kind != "noul":
                item.update(confidence=answer.confidence, probabilities=answer.probabilities)
            if kind == "score":
                # The SDK uses integer rubric indices in Python while the wire uses string keys.
                item["legend"] = {str(level): description for level, description in answer.legend.items()}
                item["probabilities"] = {str(level): value for level, value in answer.probabilities.items()}
            answers[name] = item
        return {"status": "success", "answers": answers}
    except sdk.TypeSafeAPIResponseValidationError:
        return {"status": "invalid_response"}
    except sdk.TypeSafeRateLimitError as exc:
        return {"status": "quota", "retryable": True, "retry_after": (exc.retry_after_ms or 0) / 1000}
    except sdk.TypeSafeAPITimeoutError:
        return {"status": "timeout", "retryable": True}
    except sdk.TypeSafeAPIConnectionError:
        return {"status": "api_error", "retryable": True}
    except sdk.TypeSafeAPIError as exc:
        return {"status": "api_error", "retryable": 500 <= exc.status < 600}
    except (AttributeError, KeyError, TypeError, ValueError):
        return {"status": "invalid_response"}
    except Exception:
        return {"status": "api_error"}


def main():
    # The SDK explicitly permits bodies in debug logs. This private subprocess
    # has no other logging consumers and its stderr is discarded by the parent.
    logging.disable(logging.CRITICAL)
    try:
        import typesafe_sdk
        payload = json.load(sys.stdin)
        result = system_one(typesafe_sdk, payload) if typesafe_sdk.__version__ == payload["sdk_version"] else {"status": "sdk_unavailable"}
    except ImportError:
        result = {"status": "sdk_unavailable"}
    except Exception:
        result = {"status": "api_error"}
    try:
        encoded = json.dumps(result, allow_nan=False)
    except (ValueError, TypeError, OverflowError):
        encoded = '{"status":"invalid_response"}'
    sys.stdout.write(encoded)


if __name__ == "__main__":
    main()
