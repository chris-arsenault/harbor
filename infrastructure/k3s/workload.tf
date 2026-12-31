data "aws_ssm_parameter" "trust_anchor_arn" {
  name = "/ahara/machines/trust-anchor-arn"
}

data "aws_ssm_parameter" "profile_arn" {
  name = "/ahara/machines/profile-arn"
}

data "aws_ssm_parameter" "entry_role_arn" {
  name = "/ahara/machines/entry-role-arn"
}

data "aws_ssm_parameter" "backend_role_arn" {
  name = "/ahara/machines/workloads/harbor/backend/role-arn"
}

data "aws_ssm_parameter" "cognito_client_id" {
  name = "/ahara/cognito/clients/harbor-app"
}

data "aws_ssm_parameter" "cognito_issuer_url" {
  name = "/ahara/cognito/issuer-url"
}

data "aws_ssm_parameter" "cognito_user_pool_id" {
  name = "/ahara/cognito/user-pool-id"
}

resource "kubernetes_namespace_v1" "harbor" {
  metadata {
    name = "harbor"
    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "harbor"
    }
  }
}

resource "kubernetes_deployment_v1" "backend" {
  metadata {
    name      = "harbor-backend"
    namespace = kubernetes_namespace_v1.harbor.metadata[0].name
    labels = {
      "app.kubernetes.io/name"    = "harbor-backend"
      "app.kubernetes.io/part-of" = "harbor"
    }
  }

  spec {
    replicas = 1

    strategy {
      type = "RollingUpdate"
      rolling_update {
        max_unavailable = 0
        max_surge       = 1
      }
    }

    selector {
      match_labels = {
        "app.kubernetes.io/name" = "harbor-backend"
      }
    }

    template {
      metadata {
        labels = {
          "app.kubernetes.io/name"    = "harbor-backend"
          "app.kubernetes.io/part-of" = "harbor"
        }
      }

      spec {
        priority_class_name = "apps-standard"

        container {
          name              = "backend"
          image             = "ghcr.io/chris-arsenault/harbor/backend:${var.image_tag}"
          image_pull_policy = "Always"

          security_context {
            allow_privilege_escalation = false
          }

          port {
            name           = "http"
            container_port = 8080
            protocol       = "TCP"
          }

          env {
            name  = "ALLOW_LIVE"
            value = "false"
          }
          env {
            name  = "DB_HOST"
            value = "192.168.66.3"
          }
          env {
            name  = "DB_PORT"
            value = "5432"
          }
          env {
            name  = "HARBOR_AUTH_CLIENT_ID"
            value = data.aws_ssm_parameter.cognito_client_id.value
          }
          env {
            name  = "HARBOR_AUTH_ISSUER_URL"
            value = data.aws_ssm_parameter.cognito_issuer_url.value
          }
          env {
            name  = "HARBOR_AUTH_REQUIRED"
            value = "true"
          }
          env {
            name  = "HARBOR_GIT_SHA"
            value = var.image_tag
          }
          env {
            name  = "HARBOR_LIVE_INGEST_ENABLED"
            value = "true"
          }
          env {
            name  = "OANDA_BOOK_POLL_INTERVAL_SECONDS"
            value = "300"
          }
          env {
            name  = "OANDA_BOOK_RECORDER_ENABLED"
            value = "true"
          }
          env {
            name  = "OANDA_ENV"
            value = "practice"
          }
          env {
            name  = "AWS_REGION"
            value = "us-east-1"
          }
          env {
            name  = "AWS_DEFAULT_REGION"
            value = "us-east-1"
          }
          env {
            name  = "AWS_SDK_LOAD_CONFIG"
            value = "1"
          }
          env {
            name  = "AWS_RA_BACKEND_WORKLOAD_ID"
            value = "spiffe://ahara/harbor/backend"
          }
          env {
            name  = "AWS_RA_BACKEND_ENROLLMENT_URL"
            value = "https://trust.local.ahara.io:8443"
          }
          env {
            name  = "AWS_RA_BACKEND_TRUST_ANCHOR_ARN"
            value = data.aws_ssm_parameter.trust_anchor_arn.value
          }
          env {
            name  = "AWS_RA_BACKEND_PROFILE_ARN"
            value = data.aws_ssm_parameter.profile_arn.value
          }
          env {
            name  = "AWS_RA_BACKEND_ENTRY_ROLE_ARN"
            value = data.aws_ssm_parameter.entry_role_arn.value
          }
          env {
            name  = "AWS_RA_BACKEND_ROLE_ARN"
            value = data.aws_ssm_parameter.backend_role_arn.value
          }
          env {
            name  = "AWS_RA_BACKEND_SECRET_DB_NAME"
            value = "/ahara/truenas-db/harbor/app/database"
          }
          env {
            name  = "AWS_RA_BACKEND_SECRET_DB_USER"
            value = "/ahara/truenas-db/harbor/app/username"
          }
          env {
            name  = "AWS_RA_BACKEND_SECRET_DB_PASSWORD"
            value = "/ahara/truenas-db/harbor/app/password"
          }
          env {
            name  = "AWS_RA_BACKEND_SECRET_OANDA_ACCOUNT_ID"
            value = "/ahara/harbor/oanda-account-id"
          }
          env {
            name  = "AWS_RA_BACKEND_SECRET_OANDA_API_TOKEN"
            value = "/ahara/harbor/oanda-api-token"
          }

          readiness_probe {
            http_get {
              path = "/ready"
              port = 8080
            }
            initial_delay_seconds = 10
            period_seconds        = 10
            timeout_seconds       = 5
            failure_threshold     = 18
          }

          liveness_probe {
            http_get {
              path = "/ready"
              port = 8080
            }
            initial_delay_seconds = 45
            period_seconds        = 30
            timeout_seconds       = 5
          }

          resources {
            requests = {
              cpu    = "100m"
              memory = "256Mi"
            }
            limits = {
              cpu    = "2000m"
              memory = "2Gi"
            }
          }
        }
      }
    }
  }
}

# Named `backend` so frontend nginx.conf (`proxy_pass http://backend:8080/...`)
# resolves natively inside the `harbor` namespace without config changes.
resource "kubernetes_service_v1" "backend" {
  metadata {
    name      = "backend"
    namespace = kubernetes_namespace_v1.harbor.metadata[0].name
  }

  spec {
    selector = {
      "app.kubernetes.io/name" = "harbor-backend"
    }

    port {
      name        = "http"
      port        = 8080
      target_port = 8080
    }
  }
}

resource "kubernetes_deployment_v1" "frontend" {
  metadata {
    name      = "harbor-frontend"
    namespace = kubernetes_namespace_v1.harbor.metadata[0].name
    labels = {
      "app.kubernetes.io/name"    = "harbor-frontend"
      "app.kubernetes.io/part-of" = "harbor"
    }
  }

  spec {
    replicas = 1

    strategy {
      type = "RollingUpdate"
      rolling_update {
        max_unavailable = 0
        max_surge       = 1
      }
    }

    selector {
      match_labels = {
        "app.kubernetes.io/name" = "harbor-frontend"
      }
    }

    template {
      metadata {
        labels = {
          "app.kubernetes.io/name"    = "harbor-frontend"
          "app.kubernetes.io/part-of" = "harbor"
        }
      }

      spec {
        priority_class_name = "apps-standard"

        container {
          name              = "frontend"
          image             = "ghcr.io/chris-arsenault/harbor/frontend:${var.image_tag}"
          image_pull_policy = "Always"

          port {
            name           = "http"
            container_port = 80
            protocol       = "TCP"
          }

          env {
            name  = "HARBOR_AUTH_REQUIRED"
            value = "true"
          }
          env {
            name  = "HARBOR_AUTH_CLIENT_ID"
            value = data.aws_ssm_parameter.cognito_client_id.value
          }
          env {
            name  = "HARBOR_AUTH_ISSUER_URL"
            value = data.aws_ssm_parameter.cognito_issuer_url.value
          }
          env {
            name  = "HARBOR_COGNITO_CLIENT_ID"
            value = data.aws_ssm_parameter.cognito_client_id.value
          }
          env {
            name  = "HARBOR_COGNITO_USER_POOL_ID"
            value = data.aws_ssm_parameter.cognito_user_pool_id.value
          }

          readiness_probe {
            http_get {
              path = "/health"
              port = 80
            }
            initial_delay_seconds = 3
            period_seconds        = 10
            timeout_seconds       = 5
          }

          liveness_probe {
            http_get {
              path = "/health"
              port = 80
            }
            initial_delay_seconds = 15
            period_seconds        = 30
            timeout_seconds       = 5
          }

          resources {
            requests = {
              cpu    = "25m"
              memory = "32Mi"
            }
            limits = {
              cpu    = "500m"
              memory = "128Mi"
            }
          }
        }
      }
    }
  }
}

resource "kubernetes_service_v1" "frontend" {
  metadata {
    name      = "harbor-frontend"
    namespace = kubernetes_namespace_v1.harbor.metadata[0].name
  }

  spec {
    type = "NodePort"

    selector = {
      "app.kubernetes.io/name" = "harbor-frontend"
    }

    port {
      name        = "http"
      port        = 80
      target_port = 80
      node_port   = 30091
    }
  }
}
