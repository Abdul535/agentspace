# The API itself: the shared image repository, logs, the role ECS runs it with, the task definition and the service
# (ADR-030, ADR-040).
# Terraform owns all of it except which image runs: `infra/scripts/deploy.sh` copies the latest task definition
# with a new image, migrates, and rolls the service, as CompanyOS's `ecs-deploy.sh` does.

# One image repository for every environment, so production runs the very image staging ran (ADR-040).
# `bootstrap.sh` makes it, like the state bucket: it belongs to the account, not to one environment's state.
data "aws_ecr_repository" "api" {
  name = "agentspace-api"
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/ecs/${local.name}-api"
  retention_in_days = 30
}

# The role ECS uses to start the task: pull the image, write logs, read our secrets (and nothing else).
resource "aws_iam_role" "execution" {
  name = "${local.name}-api-execution"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "read_secrets" {
  name = "read-agentspace-secrets"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = values(local.secret_arns)
    }]
  })
}

resource "aws_ecs_cluster" "this" {
  name = local.name
}

locals {
  # SIGKILL comes 120 s after SIGTERM (Fargate's most): 100 s of grace for runs, then 15 s for the last saves
  # (ADR-030 §3). The API and the worker drain the same way.
  stop_timeout = 120

  # The settings the API and the worker share: they are the same code with another command (ADR-037).
  app_environment = concat(
    [
      { name = "AGENTSPACE_SUPABASE_URL", value = var.supabase_url },
      { name = "AGENTSPACE_AUTO_MIGRATE", value = "false" },
      { name = "AGENTSPACE_SHUTDOWN_GRACE_SECONDS", value = "100" },
      # Metrics as log lines CloudWatch reads: each worker's queue depth, which scales the workers (ADR-037 §10), and
      # the runs any process's sweep ends, which the `runs_swept` alarm watches (ADR-079).
      { name = "AGENTSPACE_WORKER_METRICS", value = "cloudwatch" },
      # Each environment's metrics apart, so staging's queue never scales production's workers (ADR-040).
      { name = "AGENTSPACE_WORKER_METRICS_NAMESPACE", value = local.name },
      # Shown files' and pictures' bytes in the file store (storage.tf, ADR-086), reached through the task role.
      { name = "AGENTSPACE_STORAGE_BUCKET", value = aws_s3_bucket.files.id },
      { name = "AGENTSPACE_STORAGE_REGION", value = var.region },
    ],
    # Pool size, pooler and each task's share of the database connection budget (database.tf, ADR-081).
    local.database_environment,
    # Each session's files and commands in its own Daytona sandbox, named apart from dev and the other env (ADR-035).
    var.sandboxes_enabled ? [
      { name = "AGENTSPACE_WORKSPACE_BACKEND", value = "daytona" },
      { name = "AGENTSPACE_SANDBOX_PREFIX", value = local.name },
    ] : [],
    # Errors to Sentry, each environment's apart (ADR-096). A DSN only lets a client send events, so it isn't a secret.
    var.sentry_dsn != "" ? [
      { name = "SENTRY_DSN", value = var.sentry_dsn },
      { name = "SENTRY_ENVIRONMENT", value = var.env == "prod" ? "production" : "staging" },
    ] : [],
  )
  app_secrets = [for name, arn in local.secret_arns : { name = name, valueFrom = arn }]
}

# The settings recipe. `deploy.sh` registers a copy with the new image on every deploy, so a change here goes live
# on the next deploy. Until the first deploy it points at a tag that doesn't exist, which is why the service starts
# with 0 tasks.
resource "aws_ecs_task_definition" "api" {
  family                   = "${local.name}-api"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = "512"
  memory                   = "1024"
  execution_role_arn       = aws_iam_role.execution.arn
  # What the running code may do in AWS: the file store (storage.tf).
  task_role_arn = aws_iam_role.api_task.arn

  # ARM: the image builds natively on an Apple Silicon Mac, and Fargate ARM costs about 20% less.
  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }

  container_definitions = jsonencode([{
    name         = "api"
    image        = "${data.aws_ecr_repository.api.repository_url}:not-deployed-yet"
    essential    = true
    portMappings = [{ containerPort = 8000, protocol = "tcp" }]
    stopTimeout  = local.stop_timeout
    environment = concat(local.app_environment, [
      # Runs are taken by the worker service (workers.tf), so the API only queues them and serves streams.
      { name = "AGENTSPACE_EMBEDDED_WORKER", value = "false" },
    ])
    secrets = local.app_secrets
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.api.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "ecs"
      }
    }
  }])
}

resource "aws_ecs_service" "api" {
  name            = "${local.name}-api"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.api.arn
  launch_type     = "FARGATE"
  # 0 until the first deploy pushes an image and starts `api_min` tasks (`deploy.sh`); then the scaling policies
  # below own the count (ADR-082).
  desired_count = 0
  # A new task gets 60 s to start before failed health checks count against it.
  health_check_grace_period_seconds = 60

  # The new task starts and passes /health before the old one stops.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  # If the new task never gets healthy, ECS goes back to the old one by itself.
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = data.aws_subnets.default.ids
    security_groups  = [aws_security_group.task.id]
    assign_public_ip = true
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.api.arn
    container_name   = "api"
    container_port   = 8000
  }

  # `deploy.sh` owns which revision runs and the scaling policies how many tasks; Terraform leaves both alone after
  # creating the service.
  lifecycle {
    ignore_changes = [task_definition, desired_count]
  }

  depends_on = [aws_lb_listener.https]
}

# From `api_min` to `api_max` tasks (ADR-082). A policy adds a task when either metric is over its target, and one is
# removed only when both are well under theirs, for 15 minutes. Application Auto Scaling holds off removing tasks
# while a deploy rolls.
resource "aws_appautoscaling_target" "api" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.this.name}/${aws_ecs_service.api.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = var.api_min
  max_capacity       = var.api_max
}

# CPU: what requests and busy streams cost. Half the task's 0.5 vCPU: Fargate holds back a task that spends its share
# early in a 100 ms slice, so the slow tail grows well before the average is full; and a new task takes 3 to 4 min
# (three minutes over target, then one or so to start and pass /health), in which the load can double.
resource "aws_appautoscaling_policy" "api_cpu" {
  name               = "${local.name}-api-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.api.service_namespace
  resource_id        = aws_appautoscaling_target.api.resource_id
  scalable_dimension = aws_appautoscaling_target.api.scalable_dimension

  target_tracking_scaling_policy_configuration {
    target_value = 50
    # Another task may follow a minute after one is added: that is how long a new one takes to serve.
    scale_out_cooldown = 60
    # Slow to remove: a removed task's streams are cut and resume on the others, and a task is minutes away again.
    scale_in_cooldown = 300

    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}

# Open streams per task, which each API task logs every minute (`OpenStreams`): the load balancer counts a stream as
# one request however long it stays open, and a quiet one costs little CPU, yet all of a task's streams are cut when
# it stops. At 100 a task, a scale-in or a crash sends about a hundred streams to resume on the others at once, and
# that many streams at one event a second cost an estimated ~17% of a task's CPU, well under the CPU target.
resource "aws_appautoscaling_policy" "api_streams" {
  name               = "${local.name}-api-streams"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.api.service_namespace
  resource_id        = aws_appautoscaling_target.api.resource_id
  scalable_dimension = aws_appautoscaling_target.api.scalable_dimension

  target_tracking_scaling_policy_configuration {
    target_value       = 100
    scale_out_cooldown = 60
    scale_in_cooldown  = 300

    # The average over the API's tasks: each reports its own count, 0 included, so a new task brings it down at once.
    customized_metric_specification {
      metric_name = "OpenStreams"
      namespace   = local.name
      statistic   = "Average"
      dimensions {
        name  = "Service"
        value = "api"
      }
    }
  }
}
