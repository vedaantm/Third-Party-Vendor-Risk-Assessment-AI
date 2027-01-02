# backend/app/workflows/document_workflow.py

"""
ParseDocumentWorkflow (ADR 0050): one uploaded vendor document, parsed by
a worker instead of the API process that received it.

The parse itself never raises: it records its own failure on the
document (services/documents/pipeline.py). So an activity failure here
means the worker died mid-parse; Temporal runs it again on another worker,
and after the last attempt the document is marked interrupted, which the
vendor retries by uploading the same file again.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

NAME = "ParseDocumentWorkflow"
HEARTBEAT = timedelta(minutes=2)
ATTEMPTS = 3


@workflow.defn(name=NAME)
class ParseDocumentWorkflow:
    @workflow.run
    async def run(self, document_id: str, org_id: str, parse_seconds: int) -> None:
        try:
            await workflow.execute_activity(
                "parse_document",
                args=[document_id, org_id],
                # The parse stops itself at parse_seconds; this is for a
                # worker that stopped answering
                start_to_close_timeout=timedelta(seconds=parse_seconds + 120),
                heartbeat_timeout=HEARTBEAT,
                retry_policy=RetryPolicy(maximum_attempts=ATTEMPTS),
            )
        except ActivityError:
            await workflow.execute_activity(
                "document_interrupted",
                args=[document_id, org_id],
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(maximum_attempts=10),
            )
