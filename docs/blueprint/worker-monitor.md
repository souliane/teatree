# Worker check-ins

Configure a one-minute Sentry cron monitor for each deployment to detect a silent worker. Give it a grace period longer than one supervisor poll. Set `FACTORY_ERROR_REPORT_WORKER_MONITOR` to its slug on the worker alongside `FACTORY_ERROR_REPORT_DSN`.

A completed poll writes its local heartbeat. At most once a minute, the worker applies the same liveness probe as the kubelet and sends an `ok` check-in when the probe passes. A ready worker with admission deliberately switched off keeps checking in. A hung worker, a degraded executor or a stale boot generation misses check-ins. Sentry can alert on those misses even when the factory is down.

On normal process exit, the reporting client queues its pending summaries and allows up to two seconds to flush them. The local heartbeat also works with external reporting disabled.
