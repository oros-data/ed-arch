locals {
  create_network = var.network.existing == null
  zones          = local.create_network ? slice(data.aws_availability_zones.available[0].names, 0, var.network.zone_count) : []
}

data "aws_availability_zones" "available" {
  count = local.create_network ? 1 : 0
  state = "available"

  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }

  lifecycle {
    postcondition {
      condition     = length(self.names) >= var.network.zone_count
      error_message = "The region has fewer available availability zones than network.zone_count; lower it."
    }
  }
}

resource "aws_vpc" "main" {
  count = local.create_network ? 1 : 0

  cidr_block           = var.network.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name = "ed-arch"
  }
}

resource "aws_default_security_group" "main" {
  count = local.create_network ? 1 : 0

  vpc_id = aws_vpc.main[0].id

  tags = {
    Name = "ed-arch-default-unused"
  }
}

resource "aws_internet_gateway" "main" {
  count = local.create_network ? 1 : 0

  vpc_id = aws_vpc.main[0].id

  tags = {
    Name = "ed-arch"
  }
}

resource "aws_subnet" "tasks" {
  count = length(local.zones)

  vpc_id                  = aws_vpc.main[0].id
  availability_zone       = local.zones[count.index]
  cidr_block              = cidrsubnet(var.network.vpc_cidr, 4, count.index)
  map_public_ip_on_launch = false

  tags = {
    Name = "ed-arch-tasks-${local.zones[count.index]}"
  }
}

resource "aws_subnet" "database" {
  count = length(local.zones)

  vpc_id            = aws_vpc.main[0].id
  availability_zone = local.zones[count.index]
  cidr_block        = cidrsubnet(var.network.vpc_cidr, 4, 8 + count.index)

  tags = {
    Name = "ed-arch-database-${local.zones[count.index]}"
  }
}

resource "aws_route_table" "tasks" {
  count = local.create_network ? 1 : 0

  vpc_id = aws_vpc.main[0].id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.main[0].id
  }

  tags = {
    Name = "ed-arch-tasks"
  }
}

resource "aws_route_table_association" "tasks" {
  count = length(aws_subnet.tasks)

  subnet_id      = aws_subnet.tasks[count.index].id
  route_table_id = aws_route_table.tasks[0].id
}

locals {
  vpc_id                  = local.create_network ? aws_vpc.main[0].id : var.network.existing.vpc_id
  task_subnet_ids         = local.create_network ? aws_subnet.tasks[*].id : var.network.existing.task_subnet_ids
  database_subnet_ids     = local.create_network ? aws_subnet.database[*].id : var.network.existing.database_subnet_ids
  assign_public_ip        = local.create_network ? true : var.network.existing.assign_public_ip
  extra_task_security_ids = local.create_network ? [] : var.network.existing.task_security_group_ids
  postgres_port           = 5432
}

resource "aws_security_group" "processor" {
  name        = "ed-arch-processor"
  description = "ed-arch processor tasks: no inbound; outbound HTTPS to the AWS APIs and Postgres."
  vpc_id      = local.vpc_id
}

resource "aws_security_group" "scheduled" {
  name        = "ed-arch-scheduled"
  description = "ed-arch scheduled tasks: no inbound; outbound HTTPS to the AWS APIs only, no Postgres."
  vpc_id      = local.vpc_id
}

resource "aws_security_group" "database_clients" {
  name        = "ed-arch-database-tasks"
  description = "ed-arch migration and database user tasks: no inbound; outbound HTTPS to the AWS APIs and Postgres."
  vpc_id      = local.vpc_id
}

resource "aws_security_group" "postgres" {
  name        = "ed-arch-postgres"
  description = "ed-arch Postgres: inbound only from the processor and the database tasks, no outbound."
  vpc_id      = local.vpc_id
}

locals {
  postgres_client_security_groups = {
    processor        = aws_security_group.processor.id
    database_clients = aws_security_group.database_clients.id
  }
}

resource "aws_vpc_security_group_egress_rule" "https" {
  for_each = merge(local.postgres_client_security_groups, { scheduled = aws_security_group.scheduled.id })

  security_group_id = each.value
  description       = "HTTPS to the AWS APIs (ECR, Secrets Manager, SQS, DynamoDB, CloudWatch Logs, RDS) and image registries."
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_egress_rule" "to_postgres" {
  for_each = local.postgres_client_security_groups

  security_group_id            = each.value
  description                  = "Postgres."
  ip_protocol                  = "tcp"
  from_port                    = local.postgres_port
  to_port                      = local.postgres_port
  referenced_security_group_id = aws_security_group.postgres.id
}

resource "aws_vpc_security_group_ingress_rule" "postgres_from_clients" {
  for_each = local.postgres_client_security_groups

  security_group_id            = aws_security_group.postgres.id
  description                  = "Postgres from the ${each.key} security group."
  ip_protocol                  = "tcp"
  from_port                    = local.postgres_port
  to_port                      = local.postgres_port
  referenced_security_group_id = each.value
}
