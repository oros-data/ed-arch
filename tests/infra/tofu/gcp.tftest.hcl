mock_provider "google" {}

variables {
  project_id = "test-project"
  region     = "test-region1"
}

override_resource {
  target = google_service_account.receiver
  values = { member = "serviceAccount:ed-arch-receiver@test-project.iam.gserviceaccount.com", email = "ed-arch-receiver@test-project.iam.gserviceaccount.com", name = "projects/test-project/serviceAccounts/ed-arch-receiver@test-project.iam.gserviceaccount.com" }
}

override_resource {
  target = google_service_account.processor
  values = { member = "serviceAccount:ed-arch-processor@test-project.iam.gserviceaccount.com", email = "ed-arch-processor@test-project.iam.gserviceaccount.com", name = "projects/test-project/serviceAccounts/ed-arch-processor@test-project.iam.gserviceaccount.com" }
}

override_resource {
  target = google_service_account.scheduled
  values = { member = "serviceAccount:ed-arch-scheduled@test-project.iam.gserviceaccount.com", email = "ed-arch-scheduled@test-project.iam.gserviceaccount.com", name = "projects/test-project/serviceAccounts/ed-arch-scheduled@test-project.iam.gserviceaccount.com" }
}

override_resource {
  target = google_service_account.reprocessor
  values = { member = "serviceAccount:ed-arch-reprocessor@test-project.iam.gserviceaccount.com", email = "ed-arch-reprocessor@test-project.iam.gserviceaccount.com", name = "projects/test-project/serviceAccounts/ed-arch-reprocessor@test-project.iam.gserviceaccount.com" }
}

override_resource {
  target = google_service_account.migrator
  values = { member = "serviceAccount:ed-arch-migrator@test-project.iam.gserviceaccount.com", email = "ed-arch-migrator@test-project.iam.gserviceaccount.com", name = "projects/test-project/serviceAccounts/ed-arch-migrator@test-project.iam.gserviceaccount.com" }
}

override_resource {
  target = google_service_account.scheduler
  values = { member = "serviceAccount:ed-arch-scheduler@test-project.iam.gserviceaccount.com", email = "ed-arch-scheduler@test-project.iam.gserviceaccount.com", name = "projects/test-project/serviceAccounts/ed-arch-scheduler@test-project.iam.gserviceaccount.com" }
}

run "identities" {
  command = plan

  assert {
    condition = jsonencode({
      for name, account in {
        receiver  = google_service_account.receiver
        processor = google_service_account.processor
        scheduled = google_service_account.scheduled
        migrator  = google_service_account.migrator
        scheduler = google_service_account.scheduler
      } : name => account.account_id
      }) == jsonencode({
      receiver  = "ed-arch-receiver"
      processor = "ed-arch-processor"
      scheduled = "ed-arch-scheduled"
      migrator  = "ed-arch-migrator"
      scheduler = "ed-arch-scheduler"
    })
    error_message = "The service accounts are not named ed-arch-<identity>."
  }

  assert {
    condition     = google_project_iam_custom_role.receipt_reader.permissions == toset(["datastore.entities.get", "datastore.entities.list"])
    error_message = "The scheduled jobs' Firestore role must be read-only: get and list."
  }

  assert {
    condition = jsonencode({
      role      = google_project_iam_member.scheduled_firestore.role
      member    = google_project_iam_member.scheduled_firestore.member
      condition = google_project_iam_member.scheduled_firestore.condition[0].expression
      }) == jsonencode({
      role      = google_project_iam_custom_role.receipt_reader.id
      member    = google_service_account.scheduled.member
      condition = local.firestore_database_condition
    })
    error_message = "ed-arch-scheduled gets the read-only Firestore role on the default database only."
  }

  assert {
    condition = jsonencode({
      topic  = google_pubsub_topic_iam_member.scheduled_publisher.topic
      role   = google_pubsub_topic_iam_member.scheduled_publisher.role
      member = google_pubsub_topic_iam_member.scheduled_publisher.member
      }) == jsonencode({
      topic  = google_pubsub_topic.receipts.id
      role   = "roles/pubsub.publisher"
      member = google_service_account.scheduled.member
    })
    error_message = "ed-arch-scheduled publishes to the receipts topic only."
  }

  assert {
    condition     = length([for binding in [google_project_iam_member.scheduled_firestore] : binding if binding.member == google_service_account.processor.member]) == 0
    error_message = "ed-arch-scheduled and ed-arch-processor must not share a binding."
  }
}
