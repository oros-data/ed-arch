resource "aws_ecs_cluster" "main" {
  name = "ed-arch"
}

resource "aws_scheduler_schedule_group" "tasks" {
  name = "ed-arch"
}
