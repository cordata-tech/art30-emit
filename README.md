# art30-emit

[![CI status on main](https://github.com/cordata-tech/art30-emit/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/cordata-tech/art30-emit/actions/workflows/ci.yml)
[![art30-emit on PyPI](https://img.shields.io/pypi/v/art30-emit)](https://pypi.org/project/art30-emit/)
[![Python versions art30-emit runs on](https://img.shields.io/pypi/pyversions/art30-emit)](https://pypi.org/project/art30-emit/)
[![Licence: Apache-2.0](https://img.shields.io/badge/licence-Apache--2.0-blue)](LICENSE)

Put the OpenLineage **Art. 30 processing facet** on the wire from code that emits
nothing today.

dbt, Airflow, Spark and Flink all emit OpenLineage, and none of them emits
`purpose` or `legal_basis`. Everything else a record of processing activities needs
— what ran, what it read, what it wrote, when, and in some cases what the data is —
can be evidenced from what an organisation already runs. Those two fields cannot, so
they end up asserted in a spreadsheet beside the code and drift from it within a
quarter.

This package emits them from the thing that ran, for the systems nobody instruments:
a Lambda, a stored procedure behind a shell wrapper, a cron job, a notebook that
matters more than it should.

## Install

```bash
pip install art30-emit
```

One runtime dependency, `openlineage-python`. Python 3.12 or later.

## Use it as a context manager

```python
from art30_emit import declare

with declare(
    "acme.crm/consent-sync",
    purpose="customer-administration",
    legal_basis="contract",
    reads=["warehouse/crm_raw.consent_events"],
    writes=["warehouse/crm_curated.consent_state"],
    classify={
        "warehouse/crm_curated.consent_state": {
            "data_category": "contact",
            "subject_type": "customer",
            "residency": "eu",
            "retention": "P7Y",
        }
    },
):
    sync_consent()
```

`START` is emitted on entry and `COMPLETE` on exit. An exception emits `FAIL` with
the error message and stack trace, then continues to propagate: a record of what
happened must not change what happens.

## Use it as a command wrapper

The wrapper reaches work an import cannot — a stored procedure called from a shell
script, an SSIS step, a binary somebody compiled in 2014.

```bash
art30-emit \
    --job acme.billing/monthly-invoices \
    --purpose contract-performance \
    --legal-basis contract \
    --reads warehouse/billing_raw.usage \
    --writes warehouse/billing_curated.invoices \
    --tag warehouse/billing_curated.invoices:data_category=financial \
    --tag warehouse/billing_curated.invoices:subject_type=customer \
    -- ./run-invoicing.sh
```

The command runs unchanged and its exit status is forwarded. A non-zero status emits
`FAIL` rather than `COMPLETE`, so a record built from these events can tell an
auditor which runs finished.

A stop signal (`SIGTERM`, `SIGINT` or `SIGHUP`) is passed on to the command, and the
run ends in `FAIL` when the command dies of it. The wrapper then exits with 128 plus
the signal's number, as a shell does: 143 for `SIGTERM`.

`declare` installs no signal handler, because it runs inside your process, and Python
ends on `SIGTERM` without raising an exception. A job that a scheduler or container
may stop needs one line before its `declare` for the run to end in `FAIL`:

```python
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
```

## Where the events go

Wherever the OpenLineage client is configured to send them, through
`OPENLINEAGE_URL` or `OPENLINEAGE_CONFIG` as that client documents. A transport this
package invented would be one more thing to trust.

For a first run, with neither set, `ART30_EMIT_FILE` appends the events to a file so
you can read what was produced:

```bash
ART30_EMIT_FILE=events.jsonl art30-emit --job demo/hello --purpose demonstration \
    --legal-basis consent -- echo hello
```

## When an event cannot be sent

The work runs anyway. If the backend is down, or the client's configuration cannot be
read, `art30-emit` logs a warning that names the event and the job, and the command's
exit status or your own exception stays what it was. The record then has a gap, and the
warning is the only trace of it.

The OpenLineage client retries a lost connection before it gives up, which took about
nine seconds per event in our test with its default settings. Its `timeout` and `retry`
transport settings change that.

Where an unrecorded run is worse than one that did not happen, use `--strict`,
`declare(..., strict=True)` or `ART30_EMIT_STRICT=1`. The work then does not start
unless `START` was sent, and a `COMPLETE` that cannot be sent is an error: a non-zero
exit from the wrapper, `NotSent` from `declare`. By then the work is done, so a
scheduler that retries on failure will run it a second time. A failure of the work
itself is always the one reported.

A malformed declaration, such as a dataset without a namespace, is refused before the
work starts in either mode.

## Naming the task that launched this job

When `OPENLINEAGE_PARENT_ID` is set to `namespace/job/run_id`, every event carries
the standard `parent` run facet naming that job and run, and `root` too if
`OPENLINEAGE_ROOT_PARENT_ID` is set — the same two variables `dbt-ol` reads, so an
orchestrator already configured for dbt, such as an Airflow task using its
`lineage_parent_id` macro, needs nothing new to be named as the parent here. A
value not in that three-part form is refused with a sentence naming the shape,
rather than producing a facet with some of its fields missing. Neither variable
set, nothing changes on the wire.

## Naming the code that ran

`--repository` and `--commit` (with `--branch` and `--path` where they matter) put
the standard `sourceCodeLocation` job facet on every event, naming the code the
same way `repoUrl` and `version` do in the OpenLineage spec. A container image can
set `ART30_EMIT_REPOSITORY` and `ART30_EMIT_COMMIT` once, at build time, from the
commit CI is building, so every job the image runs reports its code without
repeating either flag:

```dockerfile
ARG GIT_COMMIT
ENV ART30_EMIT_REPOSITORY=https://github.com/acme/fund-feed \
    ART30_EMIT_COMMIT=${GIT_COMMIT}
```

A flag on the command line overrides the matching variable. Neither given,
nothing changes on the wire.

## Two rules it keeps

**It emits the published facet, not one of its own.** The schema is
[`openlineage-art30-processing-facet.json`](https://github.com/cordata-tech/qedro/blob/main/schemas/openlineage-art30-processing-facet.json),
generated from a governance model rather than written beside it, and the
classification rides on the standard `tags` dataset facet (spec 1-0-0) rather than a
private key. A second spelling of the same fields would be a private vocabulary
wearing a standard's clothes.

**It never decides anything.** No validation against a compiled list of purposes, no
guessing a legal basis from a job name, no default that fills a field nobody
declared. What the caller says is what goes on the wire, and what the caller does not
say is absent — which is the state a record has to be able to report, because *nobody
said* and *we say it is none* are different answers to an auditor.

## What reads it

Any governance layer that reads OpenLineage. [Qedro](https://github.com/cordata-tech/qedro)
turns these events into a GDPR Art. 30 record of processing activities, and
[`pipeline-runtime`](https://github.com/cordata-tech/pipeline-runtime) emits the same
facet from pipelines it executes — this is the second implementation of that schema
rather than a second definition of it.

## Licence

Apache-2.0.
