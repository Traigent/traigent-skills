# Example-side evidence with `ExampleInsightsClient`

Requires `traigent>=0.37.0`.

`ExampleInsightsClient` takes the **origin** (`https://portal.traigent.ai`), like `BackendAnalyticsClient` and `traigent plan --backend-url`; a path such as `/api/v1` raises `ValueError`. It also needs the project that owns the run: pass `project_id` or set `TRAIGENT_PROJECT_ID`, or the request is refused before it is sent. This needs SDK 0.37.0 or newer (full table in `traigent-setup-audit`).

```python
from traigent.analytics import ExampleInsightsClient

async def fetch_example_metadata(run_id: str):
    async with ExampleInsightsClient(
        backend_url="https://portal.traigent.ai",
        project_id="your-project-id",  # or set TRAIGENT_PROJECT_ID
        timeout=60.0,
    ) as client:
        job = await client.compute_scores(experiment_run_id=run_id)
        status = await client.get_job_status(job_id=job["job_id"])
        scores = await client.get_example_scores(experiment_run_id=run_id)
        quality = await client.get_dataset_quality(experiment_run_id=run_id)
        return {"status": status, "scores": scores, "quality": quality}
```
