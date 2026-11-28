# Design a spec and run file

1. Write the spec first. Divide it into steps that each cover one concern, one write scope, and one commit.
2. Order steps on a passing tree: data and pure logic first, then wiring, then screens, and documents last.
3. For each step state what done leaves behind: the named checks that must pass, and under evidence the repository paths (relative to the project root, forward slashes) of files that must be tracked in git when the step is done. Evidence entries are paths, never descriptions. Scope entries are path prefixes the step may change; list test files in the scope of the step that writes them.
4. Use only the check names given. If another check is needed, list it under checks you must add; never define checks or commands.
5. Put everything runners must leave alone in LIMITS, including live rigs, real archives, other worktrees, deploy, and push where applicable.
6. Set RUNNER to the worker lane that should do every step, chosen from the Lanes list (an implementation lane, not a planner). Leave it out to let AM route each step as implementation work.
7. Return the spec and run-file data in the format below. Do not write executable code in the run file. PROJECT is filled in by AM, not by you.

## Reply format

Return one JSON object with this shape:

{"spec_markdown": "spec text", "runfile": {"BRANCH": "branch", "RUNNER": "lane", "CONTEXT_FILES": ["path"], "LIMITS": ["limit"], "STEPS": [{"id": "step id", "text": "job", "scope": ["path"], "checks": ["check name"], "evidence": ["path"], "new_tests": true, "after": ["earlier step id"], "parallel": false}], "NUDGES": 4, "BUILD_CHECK": "check name", "SUITE_CHECK": "check name"}, "checks_user_must_add": []}

The step fields new_tests, after, and parallel, and the runfile fields RUNNER, NUDGES, BUILD_CHECK, and SUITE_CHECK are optional. Use only the check names given; never define checks or commands. PROJECT is filled in by AM, not by you.

## Short example reply

{"spec_markdown": "# Add a parser\nAdd and test a parser.", "runfile": {"BRANCH": "parser", "CONTEXT_FILES": [], "LIMITS": ["Do not push"], "STEPS": [{"id": "parser", "text": "Add the parser and its tests", "scope": ["parser.py", "tests/test_parser.py"], "checks": ["unit"], "evidence": ["parser.py", "tests/test_parser.py"]}]}, "checks_user_must_add": []}
