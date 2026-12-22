# The file store (ADR-086): the bytes of files the model shows (outputs) and of pictures in prompts and tool results,
# one object each under `<user>/<chat>/`, in a private bucket; Postgres keeps only what each one is and where. The API
# and the workers reach it through their task roles, so there is no key to keep or rotate.

# The account id in the name: bucket names are global, and this one must never clash or be guessed into existence.
resource "aws_s3_bucket" "files" {
  bucket = "${local.name}-files-${data.aws_caller_identity.current.account_id}"

  # Users' files: a `terraform destroy` must not take them with it. Empty the bucket on purpose first.
  lifecycle {
    prevent_destroy = true
  }
}

# No ACLs: only the bucket policy and IAM decide who reads what.
resource "aws_s3_bucket_ownership_controls" "files" {
  bucket = aws_s3_bucket.files.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# Never public, whatever a later policy or upload says: the browser gets bytes only through the API (ADR-086).
resource "aws_s3_bucket_public_access_block" "files" {
  bucket                  = aws_s3_bucket.files.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "files" {
  bucket = aws_s3_bucket.files.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Refuses any request that isn't over TLS.
resource "aws_s3_bucket_policy" "files" {
  bucket = aws_s3_bucket.files.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TlsOnly"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.files.arn, "${aws_s3_bucket.files.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
  # Applied after the public access block, which would otherwise race it.
  depends_on = [aws_s3_bucket_public_access_block.files]
}

resource "aws_s3_bucket_lifecycle_configuration" "files" {
  bucket = aws_s3_bucket.files.id

  # A big file goes up in parts; a server that died mid-upload leaves parts that are billed but never seen.
  rule {
    id     = "abort-unfinished-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  # Most files are looked at in the days after they're made and rarely after: S3 moves the ones nobody opens to
  # cheaper tiers by itself, and back on the next read, with no retrieval fee.
  rule {
    id     = "intelligent-tiering"
    status = "Enabled"
    filter {}
    transition {
      days          = 30
      storage_class = "INTELLIGENT_TIERING"
    }
  }
}

# What the app's code may do with the file store: read, write and delete objects, and list a chat's to delete them.
data "aws_iam_policy_document" "files" {
  statement {
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"]
    resources = ["${aws_s3_bucket.files.arn}/*"]
  }
  statement {
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.files.arn]
  }
}

# The API's own role, for what its code does in AWS (the execution role in ecs.tf only starts the task).
resource "aws_iam_role" "api_task" {
  name = "${local.name}-api-task"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "api_files" {
  name   = "file-store"
  role   = aws_iam_role.api_task.id
  policy = data.aws_iam_policy_document.files.json
}

# Workers save shown files and tool screenshots, and read pictures back for model requests.
resource "aws_iam_role_policy" "worker_files" {
  name   = "file-store"
  role   = aws_iam_role.worker_task.id
  policy = data.aws_iam_policy_document.files.json
}

# Calls to the bucket that failed after the client's retries (ADR-086): downloads of shown files answer 502 and new
# files fall back to Postgres while it lasts. Retries absorb the usual blips, so the count is 0 and one is worth a look.
resource "aws_cloudwatch_metric_alarm" "file_store_failures" {
  alarm_name          = "${local.name}-file-store-failures"
  alarm_description   = "Calls to the file store bucket failed. Check: aws logs tail ${aws_cloudwatch_log_group.api.name} --since 15m --filter-pattern '\"file store\"', and the same for ${aws_cloudwatch_log_group.worker.name}"
  namespace           = local.name
  metric_name         = "FileStoreFailures"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}
