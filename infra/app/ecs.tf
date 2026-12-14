# The four apps on ECS Fargate (Step 9.3b, D-051). One cluster, one service per app, one
# task each (the worker scales on the queue, autoscaling.tf). Tasks sit in the public
# subnets with public IPs, for OpenAI, ECR and the AWS APIs without a NAT (D-049); their
# security groups decide who may call them (network.tf).
#
# Inside the VPC the services find each other by name (Cloud Map private DNS):
#   api.support-agent.local:8002     store.support-agent.local:8001

locals {
  registry = "${data.aws_caller_identity.current.account_id}.dkr.ecr.${var.region}.amazonaws.com"
  image = {
    backend = "${local.registry}/${var.name}/backend:${var.image_tag}"
    store   = "${local.registry}/${var.name}/store-api:${var.image_tag}"
    web     = "${local.registry}/${var.name}/web:${var.image_tag}"
  }

  api_url   = "http://api.${var.name}.local:8002"
  store_url = "http://store.${var.name}.local:8001"

  ssm = { for name, p in merge(aws_ssm_parameter.secret, {
    OPENAI_API_KEY = aws_ssm_parameter.openai_api_key
    STAFF_PASSWORD = aws_ssm_parameter.staff_password
  }) : name => p.arn }

  # Settings for the api, the worker and one-off backend tasks.
  backend_env = {
    AWS_REGION       = var.region
    SQS_ENDPOINT_URL = "https://sqs.${var.region}.amazonaws.com" # unset would mean ElasticMQ
    SQS_QUEUE_URL    = aws_sqs_queue.agent_runs.url
    SQS_DLQ_URL      = aws_sqs_queue.agent_runs_dlq.url
    STORE_API_URL    = local.store_url
  }
  backend_secrets = ["DATABASE_URL", "REDIS_URL", "JWT_SECRET", "CUSTOMER_TOKEN_SECRET", "STORE_API_TOKEN", "OPENAI_API_KEY"]

  # One entry per app: its image, size, port, settings and secrets.
  apps = {
    web = {
      image   = local.image.web
      cpu     = 256
      memory  = 512
      port    = 3000
      command = null
      env = {
        STORE_API_URL   = local.store_url
        SUPPORT_API_URL = local.api_url
        TENANT_SLUG     = "demo-store"
        HOSTNAME        = "0.0.0.0" # Next.js listens on HOSTNAME; the platform may set its own
      }
      secrets         = ["STORE_API_TOKEN", "CUSTOMER_TOKEN_SECRET", "SESSION_SECRET"]
      health          = null # the load balancer checks it
      security_groups = [aws_security_group.app.id, aws_security_group.web_in.id]
      discovery       = null
    }
    api = {
      image           = local.image.backend
      cpu             = 256
      memory          = 512
      port            = 8002
      command         = null # the image's default: support-api
      env             = local.backend_env
      secrets         = local.backend_secrets
      health          = "http://127.0.0.1:8002/health/live"
      security_groups = [aws_security_group.app.id, aws_security_group.api_in.id]
      discovery       = "api"
    }
    worker = {
      image           = local.image.backend
      cpu             = 256
      memory          = 1024 # LangGraph and two database pools
      port            = null
      command         = ["support-worker"]
      env             = local.backend_env
      secrets         = local.backend_secrets
      health          = null
      security_groups = [aws_security_group.app.id]
      discovery       = null
    }
    store-api = {
      image           = local.image.store
      cpu             = 256
      memory          = 512
      port            = 8001
      command         = null
      env             = {}
      secrets         = ["STORE_DATABASE_URL", "STORE_API_TOKEN"]
      health          = "http://127.0.0.1:8001/docs"
      security_groups = [aws_security_group.app.id, aws_security_group.store_in.id]
      discovery       = "store"
    }
  }
}

data "aws_caller_identity" "current" {}

resource "aws_ecs_cluster" "main" {
  name = var.name

  setting {
    name  = "containerInsights"
    value = "disabled" # extra CloudWatch metrics cost money; the logs are enough here
  }
}

resource "aws_cloudwatch_log_group" "app" {
  for_each = merge(local.apps, { ops = null })

  name              = "/${var.name}/${each.key}"
  retention_in_days = 7
}

# --- Roles ------------------------------------------------------------------------------
# Execution role: what ECS itself needs to start a task (pull the image, read the
# secrets, write logs). Task roles: what the app inside may do.

data "aws_iam_policy_document" "ecs_tasks_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${var.name}-ecs-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

data "aws_iam_policy_document" "read_secrets" {
  statement {
    actions   = ["ssm:GetParameters"]
    resources = ["arn:aws:ssm:${var.region}:${data.aws_caller_identity.current.account_id}:parameter/${var.name}/*"]
  }
}

resource "aws_iam_role_policy" "execution_secrets" {
  name   = "read-secrets"
  role   = aws_iam_role.execution.id
  policy = data.aws_iam_policy_document.read_secrets.json
}

# Every app: ECS Exec (a shell in a running container, for support-create-user).
data "aws_iam_policy_document" "exec" {
  statement {
    actions = [
      "ssmmessages:CreateControlChannel",
      "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel",
      "ssmmessages:OpenDataChannel",
    ]
    resources = ["*"]
  }
}

# The api sends jobs; the worker receives and deletes them.
data "aws_iam_policy_document" "queue" {
  statement {
    actions = [
      "sqs:SendMessage",
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
    ]
    resources = [aws_sqs_queue.agent_runs.arn, aws_sqs_queue.agent_runs_dlq.arn]
  }
}

resource "aws_iam_role" "task" {
  for_each = local.apps

  name               = "${var.name}-${each.key}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume.json
}

resource "aws_iam_role_policy" "task_exec" {
  for_each = local.apps

  name   = "ecs-exec"
  role   = aws_iam_role.task[each.key].id
  policy = data.aws_iam_policy_document.exec.json
}

resource "aws_iam_role_policy" "task_queue" {
  for_each = toset(["api", "worker"])

  name   = "agent-runs-queue"
  role   = aws_iam_role.task[each.key].id
  policy = data.aws_iam_policy_document.queue.json
}

# --- Internal names (Cloud Map) -----------------------------------------------------------

resource "aws_service_discovery_private_dns_namespace" "main" {
  name = "${var.name}.local"
  vpc  = aws_vpc.main.id
}

resource "aws_service_discovery_service" "app" {
  for_each = { for k, a in local.apps : k => a if a.discovery != null }

  name = each.value.discovery

  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.main.id
    routing_policy = "MULTIVALUE"
    dns_records {
      type = "A"
      ttl  = 10
    }
  }
}

# --- Task definitions and services ------------------------------------------------------

resource "aws_ecs_task_definition" "app" {
  for_each = local.apps

  family                   = "${var.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task[each.key].arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([merge(
    {
      name      = each.key
      image     = each.value.image
      essential = true
      environment = [
        for k, v in each.value.env : { name = k, value = v }
      ]
      secrets = [
        for s in each.value.secrets : { name = s, valueFrom = local.ssm[s] }
      ]
      portMappings = each.value.port == null ? [] : [
        { containerPort = each.value.port, protocol = "tcp" }
      ]
      linuxParameters = { initProcessEnabled = true } # for ECS Exec
      stopTimeout     = 60                            # time to finish a request or a run's step
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.app[each.key].name
          awslogs-region        = var.region
          awslogs-stream-prefix = "ecs"
        }
      }
    },
    each.value.command == null ? {} : { command = each.value.command },
    each.value.health == null ? {} : {
      healthCheck = {
        command     = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('${each.value.health}', timeout=4)"]
        interval    = 15
        timeout     = 5
        retries     = 3
        startPeriod = 30
      }
    },
  )])
}

resource "aws_ecs_service" "app" {
  for_each = local.apps

  name                   = each.key
  cluster                = aws_ecs_cluster.main.id
  task_definition        = aws_ecs_task_definition.app[each.key].arn
  desired_count          = 1
  launch_type            = "FARGATE"
  enable_execute_command = true

  network_configuration {
    subnets          = aws_subnet.public[*].id
    security_groups  = each.value.security_groups
    assign_public_ip = true # $0.005 an hour: the way out without a NAT (D-049)
  }

  # A deployment whose new tasks keep failing stops and goes back to the last good one.
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  dynamic "load_balancer" {
    for_each = each.key == "web" ? [1] : []
    content {
      target_group_arn = aws_lb_target_group.web.arn
      container_name   = "web"
      container_port   = 3000
    }
  }
  health_check_grace_period_seconds = each.key == "web" ? 60 : null

  dynamic "service_registries" {
    for_each = each.value.discovery == null ? [] : [1]
    content {
      registry_arn = aws_service_discovery_service.app[each.key].arn
    }
  }

  # The worker's count belongs to autoscaling once it runs. Which task definition runs
  # belongs to the deploy workflow once the service exists (D-052): it registers a new
  # revision with the pushed image and rolls the service over. Terraform's image_tag only
  # chooses the images a freshly created service starts with.
  lifecycle {
    ignore_changes = [desired_count, task_definition]
  }

  depends_on = [aws_lb_listener.http, aws_iam_role_policy.execution_secrets]
}

# --- One-off admin jobs (Step 9.4, D-052) ------------------------------------------------
# The backend image with the staff password added, for creating a user without a prompt:
#   bash infra/run-task.sh ops support-create-user ... --password-env STAFF_PASSWORD
# No service runs it, so the api and worker never hold the password.

resource "aws_ecs_task_definition" "ops" {
  family                   = "${var.name}-ops"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }

  container_definitions = jsonencode([{
    name        = "ops"
    image       = local.image.backend
    essential   = true
    command     = ["support-create-user", "--help"] # always given by run-task.sh
    environment = [for k, v in local.backend_env : { name = k, value = v }]
    secrets = [
      for s in concat(local.backend_secrets, ["STAFF_PASSWORD"]) : { name = s, valueFrom = local.ssm[s] }
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.app["ops"].name
        awslogs-region        = var.region
        awslogs-stream-prefix = "ecs"
      }
    }
  }])
}
