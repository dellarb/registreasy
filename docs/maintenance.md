# Maintenance and recovery

## Deleting while pushing

Make sure nothing is being pushed to a repository before you delete from it. Online deletes do not hold pushes. A change made before you confirm stops the delete with a "registry changed" error, but the check and the removal are not atomic: a push or retag that lands while the delete runs, and points a tag at a manifest being removed, can lose that tag. **Delete and collect now** avoids this by deleting only while the registry is offline (see below).

## Reclaim disk space

Deletes leave the registry online. The push user can choose **Run now** in **Settings** for an offline collection or enable a daily window for pending cleanup. A new or previously unsaved schedule is off. When enabled, the initial time is 03:00 in `TZ` (UTC by default). Saved schedules and time zones survive restarts.

Collection closes the registry listener while requests drain. If draining or waiting for a delete takes too long, the registry reopens and skips GC. An active transfer may need to be retried. If the collector fails or times out, it stops before serving resumes. Pending work remains available for the next manual or scheduled run. Check **Settings** and `docker compose logs registreasy` for the result.

**Delete and collect now** queues the confirmed delete as a collection run. The listener closes, requests in progress finish, and the plan is checked again before anything is removed. If requests do not drain in time, or anything in the repository's tags has changed, nothing is deleted or collected: preview again to retry. A restart never repeats a queued delete; one interrupted while deleting is reported as unknown. A push still between requests when the listener closes can fail and need retrying. Scripts get the same behaviour by adding `"collect": true` to a confirmed `/api/delete` request, which answers `202`; the result appears as `last_run` in `/api/maintenance`.

The delete dialog stays open while this runs, for up to 20 minutes (the default drain, lock and collection limits). During the wait, **Cancel** becomes **Continue in background**. Choosing it (or pressing Escape) closes the dialog but lets the run carry on; the dialog stops watching, so check **Settings** for the result, which can still be a skip (for example, the registry was too busy to drain). Each status check gives up after about five seconds, so a request that hangs while the registry drains cannot keep the dialog waiting; the dialog simply checks again. If 20 minutes pass first, the dialog reports that collection is still running or the server is unreachable; raise `GC_TIMEOUT_SECONDS` only knowingly, since the dialog's wait does not grow with it. If the session expires during the wait, the dialog closes and the sign-in card appears.

When you delete a tagged OCI index or Docker manifest list, Registreasy queues its untagged child manifests for cleanup. The maintenance window rechecks tags and references before pruning those children. This covers build attestations and platform images stored under the index. Untagged manifests outside that queue, including children of indexes deleted by earlier versions, are kept available by digest.

For manual CLI collection, stop the service first and keep it stopped until the command exits. Use **Settings** to process Registreasy's index cleanup queue. The standalone Distribution command retains untagged manifests.

```bash
docker compose stop registreasy
docker compose run --rm --no-deps --entrypoint registry registreasy \
  garbage-collect /etc/distribution/config.yml
docker compose start registreasy
```

## Cold backup and restore

1. Record the pinned image reference and a known image digest to verify later.
2. Stop Registreasy with `docker compose stop registreasy`. Copy the entire mounted data directory, including hidden files and permissions. Save the Compose file, environment settings, and credentials securely with the backup. Restart the source after the copy.
3. On a fresh instance, prepare the saved Compose configuration and credentials. With the target stopped, extract the backup into an empty data directory, preserving permissions. Start the same pinned image.
4. Check `/healthz`, sign in, and pull the known reference with `docker pull HOST/REPOSITORY@sha256:DIGEST`. Verify the same digest before relying on the restored instance.

## Upgrade and roll back

Take a cold backup and keep the previous image digest. Change the Compose image to the new pinned reference, then run `docker compose pull && docker compose up -d`. Check health and pull the same known image by digest.

To roll back, stop the upgraded service, keep a separate copy of its data if needed, and restore the pre-upgrade backup into an empty data directory. Start with the previous pinned image and saved configuration, then repeat the health and pull checks. Writes made after the backup are absent from that restored copy.

## Logs

Nginx is the only public listener and logs every request with the real client address, user, method, URI and status. The Distribution registry sits behind it on loopback, so its own access log could only ever report `127.0.0.1`; that duplicate log is disabled in `registry.yml`. Set `log.accesslog.disabled: false` there, rebuild, and restart if you need the registry's view of a request while debugging, for example to see a response nginx recorded but the registry did not serve.
