# The worker service (ADR-037 change 2, ADR-038): the API's image with the `agentspace-worker` command. Workers take
# queued runs and drive them; they serve no HTTP, so no load balancer. They scale on the run queue, and a busy
# worker protects itself from scale-in so its runs aren't cut off. `deploy.sh` rolls them before the API.

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/ecs/${local.name}-worker"
  retention_in_days = 30
}

# What the worker's own code may do in AWS: only change its own scale-in protection, through the ECS agent.
resource "aws_iam_role" "worker_task" {
  name = "${local.name}-worker-task"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

data "aws_caller_identity" "current" {}

resource "aws_iam_role_policy" "worker_task_protection" {
  name = "scale-in-protection"
  role = aws_iam_role.worker_task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["ecs:UpdateTaskProtection", "ecs:GetTaskProtection"]
      Resource = "arn:aws:ecs:${var.region}:${data.aws_caller_identity.current.account_id}:task/${aws_ecs_cluster.this.name}/*"
    }]
  })
}

# Workers only call out (Postgres, Redis, model providers, sandboxes): nothing may reach them.
resource "aws_security_group" "worker" {
  name        = "${local.name}-worker-task"
  description = "${local.name} worker task: outbound only"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_egress_rule" "worker_out" {
  security_group_id = aws_security_group.worker.id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# Like the API's task definition, and `deploy.sh` swaps its image the same way.
resource "aws_ecs_task_definition" "worker" {
  family                   = "${local.name}-worker"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = "512"
  memory                   = "1024"
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.worker_task.arn

  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }

  container_definitions = jsonencode([{
    name        = "worker"
    image       = "${data.aws_ecr_repository.api.repository_url}:not-deployed-yet"
    command     = ["agentspace-worker"]
    essential   = true
    stopTimeout = local.stop_timeout
    # Each worker logs the queue depth every minute (`AGENTSPACE_WORKER_METRICS`, shared with the API); the scaling
    # policy below reads it (ADR-037 §10).
    environment = concat(local.app_environment, [
      { name = "AGENTSPACE_WORKER_CONCURRENCY", value = tostring(var.worker_slots) },
      { name = "AGENTSPACE_WORKER_SCALE_IN_PROTECTION", value = "true" },
    ])
    secrets = local.app_secrets
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.worker.name
        awslogs-region        = var.region
        awslogs-stream-prefix = "ecs"
      }
    }
  }])
}

resource "aws_ecs_service" "worker" {
  name            = "${local.name}-worker"
  cluster         = aws_ecs_cluster.this.id
  task_definition = aws_ecs_task_definition.worker.arn
  launch_type     = "FARGATE"
  # The scaling target below raises it to `workers_min`; until the first deploy pushes an image those tasks fail
  # to start, which is harmless: the running API still has its own worker until it is deployed again.
  desired_count = 0

  # New workers start before old ones stop, so the queue is always being taken from.
  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = data.aws_subnets.default.ids
    security_groups  = [aws_security_group.worker.id]
    assign_public_ip = true
  }

  # `deploy.sh` owns the revision and the scaling policy owns the count.
  lifecycle {
    ignore_changes = [task_definition, desired_count]
  }
}

resource "aws_appautoscaling_target" "worker" {
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.this.name}/${aws_ecs_service.worker.name}"
  scalable_dimension = "ecs:service:DesiredCount"
  # At least one: the queue metric comes from the workers themselves, so with none nothing would scale back up.
  min_capacity = var.workers_min
  max_capacity = var.workers_max
}

# "Backlog per worker": runs waiting plus runs being driven, as a share of all workers' slots (ADR-037 §10).
# Every worker reports the same queue, so its maximum counts it once; in-flight runs and slots add up.
resource "aws_appautoscaling_policy" "worker_backlog" {
  name               = "${local.name}-worker-backlog"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = aws_appautoscaling_target.worker.service_namespace
  resource_id        = aws_appautoscaling_target.worker.resource_id
  scalable_dimension = aws_appautoscaling_target.worker.scalable_dimension

  target_tracking_scaling_policy_configuration {
    # Add a worker before every slot is full, so a burst waits for a free slot rather than for a new task (~1 min).
    target_value       = 70
    scale_out_cooldown = 60
    # Slow to remove: a worker that just went idle is often needed again, and starting one takes a minute.
    scale_in_cooldown = 300

    customized_metric_specification {
      metrics {
        id          = "queued"
        return_data = false
        metric_stat {
          stat = "Maximum"
          metric {
            namespace   = local.name
            metric_name = "QueuedRuns"
            dimensions {
              name  = "Service"
              value = "worker"
            }
          }
        }
      }
      metrics {
        id          = "in_flight"
        return_data = false
        metric_stat {
          stat = "Sum"
          metric {
            namespace   = local.name
            metric_name = "RunsInFlight"
            dimensions {
              name  = "Service"
              value = "worker"
            }
          }
        }
      }
      metrics {
        id          = "slots"
        return_data = false
        metric_stat {
          stat = "Sum"
          metric {
            namespace   = local.name
            metric_name = "WorkerSlots"
            dimensions {
              name  = "Service"
              value = "worker"
            }
          }
        }
      }
      metrics {
        id          = "busy"
        label       = "Busy worker slots, percent"
        expression  = "100 * (queued + in_flight) / slots"
        return_data = true
      }
    }
  }
}

# Where alarms go. With `alert_email` set, AWS emails it once to confirm the subscription.
resource "aws_sns_topic" "alerts" {
  name = "${local.name}-alerts"
}

resource "aws_sns_topic_subscription" "alerts_email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# People's runs are waiting longer than a minute: what users feel (ADR-084 leaves background runs to the next alarm).
# Missing data counts as waiting too, since it means no worker is reporting at all, so a dead worker service pages
# instead of staying quiet (ADR-037 §10).
resource "aws_cloudwatch_metric_alarm" "runs_waiting" {
  alarm_name          = "${local.name}-runs-waiting"
  alarm_description   = "People's runs have waited over 60 s for a worker, or no worker is reporting. Check: aws logs tail ${aws_cloudwatch_log_group.worker.name} --since 15m"
  namespace           = local.name
  metric_name         = "OldestQueuedSeconds"
  dimensions          = { Service = "worker" }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 60
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

# Scheduled runs and background tasks' results have waited over half an hour: nobody watches them start, so they queue
# behind people's runs and use only part of each worker's slots (ADR-084), but they must not wait forever. The workers
# are at `workers_max`, or `AGENTSPACE_WORKER_BACKGROUND_SHARE` is too small for the load. No data is no backlog here;
# `runs_waiting` already pages when no worker reports.
resource "aws_cloudwatch_metric_alarm" "background_runs_waiting" {
  alarm_name          = "${local.name}-background-runs-waiting"
  alarm_description   = "Scheduled runs or background tasks' results have waited over 30 min for a worker. Check the worker count against workers_max, then: aws logs tail ${aws_cloudwatch_log_group.worker.name} --since 30m"
  namespace           = local.name
  metric_name         = "OldestBackgroundSeconds"
  dimensions          = { Service = "worker" }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 1800
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

# Runs ended as interrupted because their server went silent in Postgres and in Redis (ADR-079): a server crashed, was
# killed before its drain, or lost both. A slow database no longer gets a healthy server's runs swept, so the usual
# count is 0 and even one swept run is worth a look. Either service may sweep; the metric adds them up.
resource "aws_cloudwatch_metric_alarm" "runs_swept" {
  alarm_name          = "${local.name}-runs-swept"
  alarm_description   = "Runs were ended as interrupted because their server went silent. Check: aws logs tail ${aws_cloudwatch_log_group.worker.name} --since 15m --filter-pattern '\"was silent for\"', and the same for ${aws_cloudwatch_log_group.api.name}"
  namespace           = local.name
  metric_name         = "RunsSwept"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}
