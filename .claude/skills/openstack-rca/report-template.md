# RCA report template

Fill every section; write "none" or "unknown" instead of leaving one out.
Times are UTC (ISO 8601). Quote `ostack` output lines exactly as printed.

```text
# RCA: <short title>

## Summary
<2-3 sentences: what failed, when, most likely root cause (or "root cause
not proven"), current state.>

## Impact
<affected servers, hosts, volumes, projects or users; start and end time;
still ongoing yes/no.>

## Timeline (UTC)
<timestamp | node | service | level | message>   (5-15 lines, oldest first,
first ERROR marked)

## Hypotheses
1. <hypothesis> - confirmed | ruled out | not proven
2. ...

## Evidence
- <hypothesis 1>: <command run> -> "<quoted output line>"
- ...

## Root cause
<only from confirmed hypotheses; otherwise "root cause not proven" and the
most likely candidate, marked as a hypothesis.>

## Unknowns
<nodes that failed (error: lines), omitted or withheld lines, redacted ***
values, services or windows not searched, truncated output.>

## Operator actions (not performed by the agent)
- [fix|mitigation|check] <action for the operator to decide and perform>
```
