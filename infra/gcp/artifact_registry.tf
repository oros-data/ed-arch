resource "google_artifact_registry_repository" "images" {
  repository_id = var.artifact_registry_repository
  location      = var.region
  format        = "DOCKER"
  description   = "Container images of the ed-arch receiver and processor."

  docker_config {
    immutable_tags = true
  }

  depends_on = [google_project_service.required]
}
