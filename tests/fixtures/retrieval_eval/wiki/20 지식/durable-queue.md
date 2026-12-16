---
title: Durable finalize queue
category: knowledge
type: concept
lang: en
---

# Durable finalize queue

The Stop hook only enqueues a job; a singleton codex-worker finalizes it. A job that fails three times moves to dead_letter. Lock contention is retried after 60 seconds.
