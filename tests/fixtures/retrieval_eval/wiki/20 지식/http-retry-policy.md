---
title: HTTP retry policy
category: knowledge
type: concept
lang: en
---

# HTTP retry policy

The HTTP client retries a failed request up to five times with exponential backoff. Each retry of a job request waits longer; retry, retry, retry until the budget is spent.
