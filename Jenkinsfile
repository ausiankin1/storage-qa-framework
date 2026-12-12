// =============================================================================
// Пайплайн Storage QA: статические проверки -> сборка/развёртывание SUT -> smoke-гейт ->
// regression -> внесение сетевых сбоев -> отчёты -> гарантированная остановка стенда.
//
// Нужен агент с Docker + compose v2 и ядром Linux, в котором есть
// loop, dm-mod, iscsi_tcp, nfs и sch_netem (метка: docker-storage).
// =============================================================================
pipeline {
    agent { label 'docker-storage || built-in' }

    parameters {
        choice(name: 'SUITE', choices: ['smoke', 'regression', 'fault_injection', 'full'],
               description: 'smoke = PR gate; regression = merge; fault_injection/full = nightly')
        choice(name: 'PERF_PROFILE', choices: ['ci', 'lab'], description: 'performance thresholds profile')
        booleanParam(name: 'PATCH_BUG_1427', defaultValue: false,
                     description: 'run storage-agent with the BUG-1427 fix (verifies the fix)')
        booleanParam(name: 'KEEP_ENV', defaultValue: false, description: 'leave the SUT running for debugging')
    }

    options {
        timestamps()
        ansiColor('xterm')
        timeout(time: 90, unit: 'MINUTES')
        disableConcurrentBuilds()               // SUT uses host loop devices + fixed subnets
        buildDiscarder(logRotator(numToKeepStr: '30', artifactNumToKeepStr: '10'))
    }

    triggers {
        cron(env.BRANCH_NAME == 'main' ? 'H 2 * * *' : '')   // nightly full run on main
    }

    environment {
        COMPOSE_PROJECT_NAME = "sqa-${env.BUILD_NUMBER}"
        COMPOSE_FILE         = 'docker-compose.yml'
        ARTIFACTS            = "${env.WORKSPACE}/artifacts"
        PERF_PROFILE         = "${params.PERF_PROFILE}"
        STORAGE_AGENT_PATCH_BUG_1427 = "${params.PATCH_BUG_1427 ? '1' : '0'}"
        // ночной таймер запускает всё
        EFFECTIVE_SUITE      = "${currentBuild.getBuildCauses('hudson.triggers.TimerTrigger$TimerTriggerCause') ? 'full' : params.SUITE}"
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
                sh 'rm -rf artifacts && mkdir -p artifacts'
            }
        }

        stage('Static checks & unit tests') {
            // Выполняется в одноразовом клиентском контейнере: SUT и привилегии не нужны.
            steps {
                sh 'docker compose build client'
                sh 'scripts/run_unit.sh'
            }
            post { always { junit allowEmptyResults: true, testResults: 'artifacts/junit-unit.xml' } }
        }

        stage('Build & provision SUT') {
            steps {
                sh 'docker compose build --pull storage-target'
                sh 'docker compose up -d'
                sh 'scripts/wait_for_sut.sh 240'
            }
        }

        stage('Smoke') {
            // Fail-fast гейт: если SUT не может создавать тома/читать/писать, остальное бессмысленно.
            steps { sh 'scripts/run_tests.sh smoke' }
        }

        stage('Regression') {
            when { expression { env.EFFECTIVE_SUITE in ['regression', 'full'] } }
            steps {
                // Падение regression (например, BUG-1427) делает сборку UNSTABLE, а не FAILED,
                // поэтому fault injection всё равно запускается, и полная картина попадает в один отчёт.
                catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {
                    sh 'scripts/run_tests.sh regression'
                }
            }
        }

        stage('Network fault injection') {
            when { expression { env.EFFECTIVE_SUITE in ['fault_injection', 'full'] } }
            steps {
                catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {
                    sh 'scripts/run_tests.sh fault_injection'
                }
            }
        }

        stage('Kernel log audit') {
            when { expression { env.EFFECTIVE_SUITE != 'smoke' } }
            steps {
                catchError(buildResult: 'UNSTABLE', stageResult: 'FAILURE') {
                    sh 'scripts/run_tests.sh audit'
                }
            }
        }
    }

    post {
        always {
            sh 'scripts/collect_diagnostics.sh || true'
            junit allowEmptyResults: true, testResults: 'artifacts/junit-*.xml'
            allure includeProperties: false, jdk: '', results: [[path: 'artifacts/allure-results']]
            archiveArtifacts allowEmptyArchive: true, artifacts: 'artifacts/**', fingerprint: false
            script {
                if (!params.KEEP_ENV) {
                    sh 'scripts/teardown.sh'
                } else {
                    echo "KEEP_ENV=true: SUT left running as compose project ${env.COMPOSE_PROJECT_NAME}"
                }
            }
        }
        unstable {
            echo 'Regression or fault-injection failures - see Allure report and artifacts/diagnostics/'
        }
        cleanup { cleanWs(deleteDirs: true, notFailBuild: true) }
    }
}
