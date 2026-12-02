import test from 'node:test'
import assert from 'node:assert/strict'

import {
  PIPELINE_STAGE_IDS,
  latestLogPerStage,
  normalizeLogStatus,
  normalizeServerState,
  resolvePipelineStages,
} from '../src/utils/deploymentPipeline.mjs'

test('log statuses map to pipeline states without inventing meanings', () => {
  assert.equal(normalizeLogStatus('SUCCESS'), 'success')
  assert.equal(normalizeLogStatus('completed'), 'success')
  assert.equal(normalizeLogStatus('FAILED'), 'failed')
  assert.equal(normalizeLogStatus('STARTED'), 'working')
  assert.equal(normalizeLogStatus('INSTALLING'), 'working')
  assert.equal(normalizeLogStatus('something-new'), 'unknown')
  assert.equal(normalizeLogStatus(null), 'unknown')
})

test('server states map to pipeline states without inventing meanings', () => {
  assert.equal(normalizeServerState('CORE_PROVISIONED'), 'success')
  assert.equal(normalizeServerState('MONITORING_PENDING'), 'success')
  assert.equal(normalizeServerState('CORE_PROVISIONING'), 'working')
  assert.equal(normalizeServerState('RETRY_PENDING'), 'failed')
  assert.equal(normalizeServerState('whatever'), 'unknown')
})

test('only the newest event per stage decides the module state', () => {
  const logs = [
    { id: 1, stage: 'edge-host-observer', status: 'STARTED', created_at: '2026-12-02T10:00:00Z' },
    { id: 2, stage: 'edge-host-observer', status: 'SUCCESS', created_at: '2026-12-02T10:01:00Z' },
    { id: 3, stage: 'kamera', status: 'FAILED', created_at: '2026-12-02T10:02:00Z' },
  ]
  const newest = latestLogPerStage(logs)
  assert.equal(newest.length, 2)
  assert.equal(newest.find((log) => log.stage === 'edge-host-observer').status, 'SUCCESS')
  assert.equal(newest.find((log) => log.stage === 'kamera').status, 'FAILED')
})

test('without a provisioning payload, only the agent stage resolves from logs', () => {
  const stages = resolvePipelineStages({
    device: { id: 'raspi-ztd3', status: 'PROVISIONED', provisioned_at: '2026-12-02T10:28:41Z' },
    logs: [
      { id: 1, stage: 'edge-host-observer', status: 'SUCCESS', log_output: '', created_at: '2026-12-02T10:28:41Z' },
    ],
  })
  assert.deepEqual(stages.map((stage) => stage.id), PIPELINE_STAGE_IDS)
  assert.equal(stages[0].status, 'unknown')
  assert.equal(stages[1].status, 'unknown')
  assert.equal(stages[2].status, 'success')
  assert.match(stages[2].detail, /edge-host-observer/)
  assert.equal(stages[3].status, 'unknown')
  // No attempt count is invented when the backend reported none.
  assert.equal(stages[2].attempt, null)
})

test('a failed newest log event fails the agent stage and points at a real action', () => {
  const stages = resolvePipelineStages({
    device: { id: 'raspi-ztd3', status: 'FAILED' },
    logs: [
      { id: 1, stage: 'kamera', status: 'STARTED', created_at: '2026-12-02T10:00:00Z' },
      { id: 2, stage: 'kamera', status: 'FAILED', log_output: 'exit code 1\ntraceback...', created_at: '2026-12-02T10:01:00Z' },
    ],
  })
  const agent = stages[2]
  assert.equal(agent.status, 'failed')
  assert.match(agent.detail, /kamera: exit code 1/)
  // v1-only failure: no automatic-retry claim, a real next action instead.
  assert.equal(agent.retryNote, '')
  assert.deepEqual(agent.nextAction, { label: 'Start provisioning again', to: '/deployments' })
})

test('an in-progress log event marks the agent stage as working', () => {
  const stages = resolvePipelineStages({
    device: { id: 'raspi-ztd3', status: 'PROVISIONING' },
    logs: [{ id: 1, stage: 'kamera', status: 'STARTED', created_at: '2026-12-02T10:00:00Z' }],
  })
  assert.equal(stages[2].status, 'working')
})

test('with no logs and no device signal, the agent stage is unknown, not pending', () => {
  const stages = resolvePipelineStages({ device: null, logs: [] })
  assert.equal(stages[2].status, 'unknown')
  assert.match(stages[2].detail, /No deployment events/)
})

test('a whitelisted device that never provisioned is pending, not failed', () => {
  const stages = resolvePipelineStages({
    device: { id: 'raspi-lab-01', status: 'WHITELISTED', created_at: '2026-12-02T09:00:00Z' },
    logs: [],
  })
  assert.equal(stages[2].status, 'pending')
})

test('a full provisioning payload lights up all four stages', () => {
  const stages = resolvePipelineStages({
    device: { id: 'raspi-ztd3', status: 'PROVISIONED' },
    logs: [{ id: 1, stage: 'edge-host-observer', status: 'SUCCESS', created_at: '2026-12-02T10:28:41Z' }],
    provisioning: {
      server_state: 'MONITORING_PENDING',
      profile_state: 'ASSIGNED',
      authorization_issued_at: '2026-12-02T06:30:00Z',
      hubbrain: { status: 'paired', paired_at: '2026-12-02T10:35:00Z' },
      attempt: 1,
      updated_at: '2026-12-02T10:35:00Z',
    },
  })
  assert.deepEqual(stages.map((stage) => stage.status), ['success', 'success', 'success', 'success'])
  assert.equal(stages[3].detail, 'Hub paired.')
})

test('a V2 retry state fails the agent stage and reports the automatic retry', () => {
  const stages = resolvePipelineStages({
    device: { id: 'raspi-ztd3', status: 'PROVISIONING' },
    logs: [],
    provisioning: {
      server_state: 'RETRY_PENDING',
      profile_state: 'ASSIGNED',
      authorization_issued_at: '2026-12-02T06:30:00Z',
      hubbrain: null,
      attempt: 3,
      updated_at: '2026-12-02T10:40:00Z',
    },
  })
  const agent = stages[2]
  assert.equal(agent.status, 'failed')
  assert.equal(agent.attempt, 3)
  assert.match(agent.retryNote, /Retrying automatically/)
  assert.equal(agent.nextAction, null)
  // Monitoring has not been reached while the agent stage is retrying.
  assert.equal(stages[3].status, 'pending')
})
