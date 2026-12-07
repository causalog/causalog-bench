# Examples

- `alpenglow-A.trace.jsonl`: Alpenglow incident A recorded with `openai/gpt-oss-120b`, as a trace-format v1 file.
  It was recorded before v1 existed and converted, so `session_start.source.upgraded_from` is `poc-v0` and
  `params` is `null` (not captured).
- `alpenglow-report.html`: Causalog's report on that run's three incidents. Event numbers in the report come from the
  original recording and are one lower than in the v1 trace, where event 0 is `session_start`.
