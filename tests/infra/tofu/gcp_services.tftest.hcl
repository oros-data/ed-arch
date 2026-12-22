mock_provider "google" {}

variables {
  project_id   = "test-project"
  region       = "test-region1"
  state_bucket = "test-bucket"
  image_tag    = "0123456789ab"
}

override_data {
  target = data.terraform_remote_state.base
  values = {
    outputs = {
      artifact_registry_url         = "test-region1-docker.pkg.dev/test-project/ed-arch"
      receiver_service_account      = "ed-arch-receiver@test-project.iam.gserviceaccount.com"
      processor_service_account     = "ed-arch-processor@test-project.iam.gserviceaccount.com"
      scheduled_service_account     = "ed-arch-scheduled@test-project.iam.gserviceaccount.com"
      scheduler_service_account     = "ed-arch-scheduler@test-project.iam.gserviceaccount.com"
      reprocessor_service_account   = "ed-arch-reprocessor@test-project.iam.gserviceaccount.com"
      firestore_checkpoint_document = "receipts-reprocessor/checkpoints"
      pubsub_topic_name             = "events"
      pubsub_subscription_name      = "processer"
      cloud_sql_connection_name     = "test-project:test-region1:ed-arch"
      database_name                 = "edarch"
      processor_database_user       = "ed-arch-processor@test-project.iam"
      secret_ids = {
        identifier_encryption_keyring  = "a"
        identifier_blind_index_keyring = "b"
      }
    }
  }
}

run "no_scheduled_tasks_by_default" {
  command = plan

  assert {
    condition     = length(var.scheduled_tasks) == 0 && length(google_cloud_run_v2_job.scheduled) == 0 && length(google_cloud_scheduler_job.scheduled) == 0
    error_message = "scheduled_tasks must be empty by default and create nothing."
  }

  assert {
    condition     = google_cloud_run_v2_service.receiver.name == "ed-arch-receiver"
    error_message = "The receiver service must be named like the AWS receiver function."
  }
}

run "scheduled_job_runs_as_the_dedicated_account" {
  command = plan

  variables {
    scheduled_tasks = {
      sweep = { schedule_expression = "0 * * * *", command = ["python", "-m", "processor.sweep"] }
    }
  }

  assert {
    condition = jsonencode({
      runs_as    = google_cloud_run_v2_job.scheduled["sweep"].template[0].template[0].service_account
      started_by = google_cloud_scheduler_job.scheduled["sweep"].http_target[0].oauth_token[0].service_account_email
      }) == jsonencode({
      runs_as    = "ed-arch-scheduled@test-project.iam.gserviceaccount.com"
      started_by = "ed-arch-scheduler@test-project.iam.gserviceaccount.com"
    })
    error_message = "A scheduled job must run as ed-arch-scheduled, never as the processor, and be started by ed-arch-scheduler."
  }
}

run "scheduled_task_name_is_validated" {
  command = plan

  variables {
    scheduled_tasks = {
      Bad_Name = { schedule_expression = "0 * * * *", command = ["x"] }
    }
  }

  expect_failures = [var.scheduled_tasks]
}

run "reprocessor_job_runs_its_own_image_as_its_own_account_on_a_schedule" {
  command = plan

  assert {
    condition = {
      runs_as    = google_cloud_run_v2_job.reprocessor.template[0].template[0].service_account
      image      = google_cloud_run_v2_job.reprocessor.template[0].template[0].containers[0].image
      timeout    = google_cloud_run_v2_job.reprocessor.template[0].template[0].timeout
      retries    = google_cloud_run_v2_job.reprocessor.template[0].template[0].max_retries
      schedule   = google_cloud_scheduler_job.reprocessor[0].schedule
      started_by = google_cloud_scheduler_job.reprocessor[0].http_target[0].oauth_token[0].service_account_email
      invoker    = google_cloud_run_v2_job_iam_member.scheduler_runs_reprocessor.member
      } == {
      runs_as    = "ed-arch-reprocessor@test-project.iam.gserviceaccount.com"
      image      = "test-region1-docker.pkg.dev/test-project/ed-arch/reprocessor:0123456789ab"
      timeout    = "900s"
      retries    = 0
      schedule   = "*/15 * * * *"
      started_by = "ed-arch-scheduler@test-project.iam.gserviceaccount.com"
      invoker    = "serviceAccount:ed-arch-scheduler@test-project.iam.gserviceaccount.com"
    }
    error_message = "The reprocessor job must run the reprocessor image as ed-arch-reprocessor, never retried, and be started every 15 minutes by ed-arch-scheduler."
  }

  assert {
    condition = {
      for env in google_cloud_run_v2_job.reprocessor.template[0].template[0].containers[0].env : env.name => env.value
      if contains(["RECEIPT_STORE", "MESSAGING", "FIRESTORE_COLLECTION", "FIRESTORE_CHECKPOINT_DOCUMENT", "PUBSUB_TOPIC"], env.name)
      } == {
      RECEIPT_STORE                 = "firestore"
      MESSAGING                     = "pubsub"
      FIRESTORE_COLLECTION          = "receipts"
      FIRESTORE_CHECKPOINT_DOCUMENT = "receipts-reprocessor/checkpoints"
      PUBSUB_TOPIC                  = "events"
    }
    error_message = "The reprocessor must reach the receipts collection, its checkpoint document and the receipts topic."
  }
}

run "reprocessor_settings_reach_the_job_and_the_schedule_can_be_left_out" {
  command = plan

  variables {
    reprocessor_settings = { REPROCESSOR_PROJECT = "acme", REPROCESSOR_MAX_COUNT = "100" }
    reprocessor_schedule = null
  }

  assert {
    condition = length(google_cloud_scheduler_job.reprocessor) == 0 && contains(
      [for env in google_cloud_run_v2_job.reprocessor.template[0].template[0].containers[0].env : "${env.name}=${env.value}"],
      "REPROCESSOR_PROJECT=acme"
    )
    error_message = "reprocessor_settings must become the job's environment, and a null schedule must create no scheduler job."
  }
}

run "reprocessor_settings_are_only_reprocessor_variables" {
  command = plan

  variables {
    reprocessor_settings = { FIRESTORE_COLLECTION = "other" }
  }

  expect_failures = [var.reprocessor_settings]
}
