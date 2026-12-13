# The load balancer (Step 9.3b, D-051): the one way in, for the web only. Only CloudFront
# can reach it (network.tf), and it forwards only requests carrying CloudFront's secret
# header, so another CloudFront distribution can't use it either. HTTP between CloudFront
# and here; HTTPS from the browser to CloudFront (cloudfront.tf).

resource "random_password" "origin_secret" {
  length  = 48
  special = false
}

resource "aws_lb" "main" {
  name               = var.name
  load_balancer_type = "application"
  internal           = false
  subnets            = aws_subnet.public[*].id
  security_groups    = [aws_security_group.alb.id]

  # Live updates (SSE) keep a connection open; the api pings every 15 s, CloudFront
  # waits up to 60 s between packets, so 120 s idle never cuts a live stream.
  idle_timeout = 120
}

resource "aws_lb_target_group" "web" {
  name        = "${var.name}-web"
  target_type = "ip" # Fargate tasks register by IP
  port        = 3000
  protocol    = "HTTP"
  vpc_id      = aws_vpc.main.id

  # /login renders without calling the APIs, so a slow store doesn't take the site down.
  health_check {
    path                = "/login"
    matcher             = "200"
    interval            = 15
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }

  deregistration_delay = 30
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  port              = 80
  protocol          = "HTTP"

  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      message_body = "Forbidden"
      status_code  = "403"
    }
  }
}

resource "aws_lb_listener_rule" "from_cloudfront" {
  listener_arn = aws_lb_listener.http.arn
  priority     = 10

  condition {
    http_header {
      http_header_name = "X-Origin-Verify"
      values           = [random_password.origin_secret.result]
    }
  }

  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.web.arn
  }
}
