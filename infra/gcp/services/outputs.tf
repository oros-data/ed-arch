output "receiver_url" {
  description = "HTTPS URL senders post events to, as <url>/<project>/<source> with the X-Webhook-Token header."
  value       = google_cloud_run_v2_service.receiver.uri
}

output "processor_worker_pool" {
  description = "Name of the processor's Cloud Run worker pool."
  value       = google_cloud_run_v2_worker_pool.processor.name
}

output "image_tag" {
  description = "Image tag both services run."
  value       = var.image_tag
}

output "scheduled_jobs" {
  description = "Cloud Run job of each scheduled task, by name."
  value       = { for name, job in google_cloud_run_v2_job.scheduled : name => job.name }
}

output "reprocessor_job" {
  description = "Name of the reprocessor Cloud Run job, which Cloud Scheduler starts and an operator runs by hand with gcloud run jobs execute, overriding REPROCESSOR_* per run."
  value       = google_cloud_run_v2_job.reprocessor.name
}
