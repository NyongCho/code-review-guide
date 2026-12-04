"""Explicit requirements in the original head commit. Commit text never supplies a command."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class RegressionTest:
    path: str | None
    requires_pre_fix_failure: bool


DIRECTIVE = re.compile(r"(?:please\s+)?(?:add|include|create|write)\s+(?:a\s+)?(?:new\s+)?regression test"
                       r"(?=$|[.!]|\s+(?:in|at|as|for|that|which|to|covering)\b)", re.I)
PRIOR_FAILURE = re.compile(r"\b(?:that|which|must|should|to|and)\s+(?:be\s+)?(?:fails?|red)\s+"
                           r"(?:before\b|(?:on|against|with)\s+(?:the\s+)?"
                           r"(?:original|old|buggy|unfixed|pre-fix)\b|without\s+(?:the\s+)?fix\b)", re.I)


def direct_request(sentence: str) -> bool:
    if re.search(r"\b(?:only if|if (?:needed|necessary)|unless)\b", sentence, re.I):
        return False
    if re.match(r"(?:please\s+)?(?:fix|handle|correct|support|update)\b", sentence, re.I):
        return any(DIRECTIVE.match(clause) for clause in re.split(r"\s+and\s+", sentence, flags=re.I)[1:])
    return bool(DIRECTIVE.match(sentence))


def requested_regression_test(state: dict) -> RegressionTest | None:
    """Parse affirmative requests and explicit trailers from the original review input."""
    message = (state.get("intent") or {}).get("head_commit_message") or ""
    paths = set()
    requests = 0
    requires_pre_fix_failure = False
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", message):
        sentence = re.sub(r"^[-*]\s+", "", sentence.strip())
        trailer = re.fullmatch(r"Required-Regression-Test:[ \t]*(.*)", sentence, re.I)
        clause = re.match(r"A new unittest module (\S+) must (?:exercise|assert|cover|test)\b", sentence, re.I)
        if trailer:
            paths.add(trailer[1].strip("`"))
        elif clause:
            paths.add(clause[1].strip("`"))
            requests += 1
        elif direct_request(sentence):
            locations = re.findall(r"\b(?:in|at|as)\s+`?(tests/[\w./-]+\.py)\b", sentence, re.I)
            paths.update(locations)
            requests += 1
        elif not re.match(r"(?:it|(?:the|this) (?:new )?(?:regression )?test) must\b", sentence, re.I):
            continue
        requires_pre_fix_failure |= bool(PRIOR_FAILURE.search(sentence))
    if not requests and not paths:
        return None
    path = next(iter(paths)) if len(paths) == 1 and requests <= 1 else ""
    supported = re.fullmatch(r"tests/test_[A-Za-z0-9_]+\.py", path)
    return RegressionTest(path if supported else None, requires_pre_fix_failure)


# Installed by the protected controller only for these exact project commands.
DISCOVERY_COMMANDS = (["python3", "-m", "unittest", "discover"],
                      ["python3", "-m", "unittest", "discover", "-s", "tests"])

# Execute the normal unittest CLI inside its existing container. The controller
# accepts the marker only alongside a zero exit code and a matching Git blob.
DISCOVERY_OBSERVER = r"""
import os
import runpy
import sys
import unittest

expected = os.path.abspath(sys.argv[1])
marker = ("\n" + sys.argv[2] + "\n").encode()
del sys.argv[1:3]
sys.path[0] = os.getcwd()
add_success = unittest.TextTestResult.addSuccess

def observe(result, case):
    add_success(result, case)
    try:
        module = sys.modules.get(type(case).__module__)
        if os.path.abspath(getattr(module, '__file__', '') or '') == expected:
            os.write(1, marker)
            unittest.TextTestResult.addSuccess = add_success
    except (OSError, TypeError, ValueError):
        pass  # An unavailable witness must preserve the suite's own result.

unittest.TextTestResult.addSuccess = observe
runpy.run_module("unittest", run_name="__main__", alter_sys=True)
"""
