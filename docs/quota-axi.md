# The quota-axi contract

`quota-axi` is an external command outside this repository. `agent-route --pick`, `plan-failover` and `t3-delegate-guard` read plan quota from it. Any adapter on `PATH` that prints this JSON shape for `--json` works.

```json
{
  "generatedAt": "2026-01-01T00:00:00Z",
  "providers": [
    {
      "provider": "codex",
      "state": {"status": "fresh", "refreshedAt": "2026-01-01T00:00:00Z"},
      "quotaSemantics": {
        "effectiveAvailability": [
          {
            "scope": "all_models",
            "status": "known",
            "effectivePercentRemaining": 75,
            "selection": {"spendPriority": 50}
          }
        ]
      },
      "windows": []
    }
  ]
}
```
