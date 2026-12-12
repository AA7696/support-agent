# The job queue (Step 9.2, D-008): the same two queues ElasticMQ plays locally (D-019),
# with the same settings (docker/elasticmq.conf).

resource "aws_sqs_queue" "agent_runs_dlq" {
  name                      = "${var.name}-agent-runs-dlq"
  message_retention_seconds = 1209600 # 14 days, the most SQS allows: time to look
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue" "agent_runs" {
  name                       = "${var.name}-agent-runs"
  visibility_timeout_seconds = 300 # a run gets 5 minutes before another worker may take it
  receive_wait_time_seconds  = 20  # long polling: fewer, cheaper empty receives
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.agent_runs_dlq.arn
    maxReceiveCount     = 3 # SQS_MAX_RECEIVES
  })
}

# Only agent-runs may send its failures to the dead-letter queue.
resource "aws_sqs_queue_redrive_allow_policy" "agent_runs_dlq" {
  queue_url = aws_sqs_queue.agent_runs_dlq.id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.agent_runs.arn]
  })
}
