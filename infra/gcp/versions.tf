terraform {
  required_version = "1.11.6"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "8.11.0"
    }
  }

  backend "gcs" {
    prefix = "ed-arch/base"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}
