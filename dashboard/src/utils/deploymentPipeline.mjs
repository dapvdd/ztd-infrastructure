// Deployment pipeline stage resolution.
//
// The pipeline models the real provisioning V2 flow:
//   1 Profile -> 2 Authorization -> 3 Agent pull & install -> 4 Monitoring (hubbrain)
// A stage only reports a state the backend actually reported. Stages without a
// data source stay 'unknown': the UI says so instead of guessing a status.
//
// Data sources, all already fetched by the dashboard (no new endpoint yet):
// - device: GET /api/v1/devices/{id} (DeviceResponse: status, provisioned_at)
// - logs:   GET /api/v1/devices/{id}/logs (DeploymentLog: stage, status,
//   log_output, created_at). Log statuses written by the backend are
//   STARTED / SUCCESS / FAILED; agent-v2 module events use the same words
//   (completed maps to SUCCESS via normalizeLogStatus).
// - provisioning (optional): the provisioning V2 status payload for this device.
//   NOT WIRED YET. The dashboard-facing V2 status endpoint path must be
//   confirmed against the live bundle on the VPS before this is connected.
//   When it is, pass it here and stages 1, 2 and 4 light up. Expected shape:
//     {
//       server_state: 'CORE_PROVISIONING' | 'CORE_PROVISIONED' |
//         'MONITORING_PENDING' | 'RETRY_PENDING' | ...,
//       profile_state: 'ASSIGNED' | ...,
//       authorization_issued_at: string | null,
//       hubbrain: { status: 'paired' | 'active' | ..., paired_at: string | null } | null,
//       attempt: number | null,
//       updated_at: string | null,
//     }
//
// Retry honesty: the agent (v2, pull-based) re-checks the desired state on its
// next poll cycle and retries a failed stage by itself, so a failed stage flips
// back to 'working' when the next cycle reports it. That retry note is only
// shown when the V2 payload is present. Without it, a failed stage points at
// the real next action (start provisioning again from Deployments) instead of
// claiming an automatic retry that the v1 SSH flow does not do.

export const PIPELINE_POLL_INTERVAL_MS = 15_000

export const PIPELINE_STAGE_IDS = ['profile', 'authorization', 'agent-install', 'monitoring']

const STAGE_META = {
  profile: {
    title: 'Profile',
    description: 'Device profile created and assigned in the provisioning registry.',
  },
  authorization: {
    title: 'Authorization',
    description: 'Enrollment authorization issued so the device may pull its configuration.',
  },
  'agent-install': {
    title: 'Agent pull & install',
    description: 'Agent pulled its configuration and installed the assigned modules.',
  },
  monitoring: {
    title: 'Monitoring (hubbrain)',
    description: 'Hub paired with the Monitoring service and reporting telemetry.',
  },
}

const UNKNOWN_REASON =
  'The provisioning registry is not connected to this view yet, so this stage cannot be confirmed from the data the dashboard already fetches.'

// Map a backend log status to a pipeline state. Unknown words stay unknown:
// inventing a mapping for a status the code has never seen would fake a state.
export function normalizeLogStatus(rawStatus) {
  const status = String(rawStatus ?? '').trim().toUpperCase()
  if (['SUCCESS', 'COMPLETED', 'DONE', 'OK'].includes(status)) return 'success'
  if (['FAILED', 'FAILURE', 'ERROR'].includes(status)) return 'failed'
  if (['STARTED', 'INSTALLING', 'RUNNING', 'IN_PROGRESS', 'PENDING', 'RETRYING'].includes(status)) {
    return 'working'
  }
  return 'unknown'
}

// Map a provisioning V2 server_state to a pipeline state. Anything unlisted
// stays unknown rather than being forced into a stage.
export function normalizeServerState(rawState) {
  const state = String(rawState ?? '').trim().toUpperCase()
  if (['CORE_PROVISIONED', 'MONITORING_PENDING'].includes(state)) return 'success'
  if (['CORE_PROVISIONING'].includes(state)) return 'working'
  if (['RETRY_PENDING', 'FAILED'].includes(state)) return 'failed'
  return 'unknown'
}

// Newest event per stage, mirroring the "current module state" rule used by
// DeploymentsView: counting every historical row would keep a module marked
// as installing long after its success event arrived.
export function latestLogPerStage(logs) {
  const latest = new Map()
  for (const log of Array.isArray(logs) ? logs : []) {
    const key = String(log?.stage ?? 'unknown')
    const seen = latest.get(key)
    if (!seen) {
      latest.set(key, log)
      continue
    }
    const byTime = new Date(log.created_at) - new Date(seen.created_at)
    if (byTime > 0 || (byTime === 0 && (log.id ?? 0) > (seen.id ?? 0))) latest.set(key, log)
  }
  return [...latest.values()]
}

function firstLine(text, maxLength = 160) {
  const line = String(text ?? '').split('\n').find((part) => part.trim() !== '') ?? ''
  const trimmed = line.trim()
  return trimmed.length > maxLength ? `${trimmed.slice(0, maxLength - 1)}…` : trimmed
}

function unknownStage(id) {
  return { ...STAGE_META[id], id, status: 'unknown', detail: UNKNOWN_REASON, updatedAt: null, attempt: null, retryNote: '', nextAction: null }
}

function resolveProfileStage(provisioning) {
  if (!provisioning) return unknownStage('profile')
  if (String(provisioning.profile_state ?? '').trim().toUpperCase() === 'ASSIGNED') {
    return {
      ...STAGE_META.profile,
      id: 'profile',
      status: 'success',
      detail: 'Profile assigned.',
      updatedAt: provisioning.updated_at ?? null,
      attempt: null,
      retryNote: '',
      nextAction: null,
    }
  }
  // The agent can only be past discovery when a profile exists.
  if (normalizeServerState(provisioning.server_state) !== 'unknown') {
    return {
      ...STAGE_META.profile,
      id: 'profile',
      status: 'success',
      detail: 'Profile assigned.',
      updatedAt: provisioning.updated_at ?? null,
      attempt: null,
      retryNote: '',
      nextAction: null,
    }
  }
  return {
    ...STAGE_META.profile,
    id: 'profile',
    status: 'pending',
    detail: 'Waiting for a profile to be created for this device.',
    updatedAt: provisioning.updated_at ?? null,
    attempt: null,
    retryNote: '',
    nextAction: null,
  }
}

function resolveAuthorizationStage(provisioning, profileStatus) {
  if (!provisioning) return unknownStage('authorization')
  if (provisioning.authorization_issued_at) {
    return {
      ...STAGE_META.authorization,
      id: 'authorization',
      status: 'success',
      detail: 'Authorization issued.',
      updatedAt: provisioning.authorization_issued_at,
      attempt: null,
      retryNote: '',
      nextAction: null,
    }
  }
  if (profileStatus === 'success') {
    return {
      ...STAGE_META.authorization,
      id: 'authorization',
      status: 'working',
      detail: 'Profile assigned. Waiting for the enrollment authorization.',
      updatedAt: provisioning.updated_at ?? null,
      attempt: null,
      retryNote: '',
      nextAction: null,
    }
  }
  return {
    ...STAGE_META.authorization,
    id: 'authorization',
    status: 'pending',
    detail: 'Waiting for the profile stage to complete.',
    updatedAt: provisioning.updated_at ?? null,
    attempt: null,
    retryNote: '',
    nextAction: null,
  }
}

function resolveAgentStage({ device, logs, provisioning }) {
  const newest = latestLogPerStage(logs).map((log) => ({ log, state: normalizeLogStatus(log?.status) }))
  const failed = newest.find((entry) => entry.state === 'failed')
  const working = newest.find((entry) => entry.state === 'working')
  const succeeded = newest.filter((entry) => entry.state === 'success')
  const serverState = normalizeServerState(provisioning?.server_state)
  const attempt = Number.isInteger(provisioning?.attempt) ? provisioning.attempt : null
  const base = { ...STAGE_META['agent-install'], id: 'agent-install', attempt, retryNote: '', nextAction: null }

  // A failure reported by either source is a failure; the log carries the detail.
  if (failed || serverState === 'failed') {
    return {
      ...base,
      status: 'failed',
      detail: failed
        ? `${failed.log.stage}: ${firstLine(failed.log.log_output) || 'Failed.'}`
        : 'Agent install failed.',
      updatedAt: failed?.log.created_at ?? provisioning?.updated_at ?? null,
      retryNote: provisioning
        ? 'Retrying automatically: the agent re-checks the desired state on its next poll cycle.'
        : '',
      nextAction: provisioning ? null : { label: 'Start provisioning again', to: '/deployments' },
    }
  }
  if (working || serverState === 'working') {
    const entry = working
    return {
      ...base,
      status: 'working',
      detail: entry ? `${entry.log.stage}: installing…` : 'Agent is pulling and installing.',
      updatedAt: entry?.log.created_at ?? provisioning?.updated_at ?? null,
    }
  }
  if (succeeded.length > 0 || serverState === 'success' || device?.provisioned_at) {
    const latestSuccess = [...succeeded].sort(
      (a, b) => new Date(b.log.created_at) - new Date(a.log.created_at),
    )[0]
    const modules = succeeded.map((entry) => entry.log.stage).filter(Boolean)
    return {
      ...base,
      status: 'success',
      detail: latestSuccess
        ? `Installed: ${modules.join(', ')}.`
        : 'Agent installed and running.',
      updatedAt: latestSuccess?.log.created_at ?? device?.provisioned_at ?? provisioning?.updated_at ?? null,
    }
  }
  // No log events: fall back to the device record, which is the backend's own
  // provisioning state for this device. WHITELISTED means registered but not
  // provisioned yet; anything else without logs is not a state to invent.
  const deviceStatus = String(device?.status ?? '').trim().toUpperCase()
  if (deviceStatus === 'PROVISIONING') {
    return { ...base, status: 'working', detail: 'Provisioning in progress.', updatedAt: device?.last_seen ?? null }
  }
  if (deviceStatus === 'FAILED') {
    return {
      ...base,
      status: 'failed',
      detail: 'Provisioning failed.',
      updatedAt: device?.last_seen ?? null,
      retryNote: '',
      nextAction: { label: 'Start provisioning again', to: '/deployments' },
    }
  }
  if (deviceStatus === 'WHITELISTED') {
    return { ...base, status: 'pending', detail: 'Device registered. Provisioning has not started.', updatedAt: device?.created_at ?? null }
  }
  if (deviceStatus === 'PROVISIONED') {
    return { ...base, status: 'success', detail: 'Agent installed and running.', updatedAt: device?.provisioned_at ?? null }
  }
  return {
    ...base,
    status: 'unknown',
    detail: 'No deployment events reported for this device yet.',
    updatedAt: null,
  }
}

function resolveMonitoringStage(provisioning, profileStatus) {
  if (!provisioning) return unknownStage('monitoring')
  const hubStatus = String(provisioning.hubbrain?.status ?? '').trim().toLowerCase()
  if (['paired', 'active'].includes(hubStatus)) {
    return {
      ...STAGE_META.monitoring,
      id: 'monitoring',
      status: 'success',
      detail: `Hub ${hubStatus}.`,
      updatedAt: provisioning.hubbrain?.paired_at ?? provisioning.updated_at ?? null,
      attempt: null,
      retryNote: '',
      nextAction: null,
    }
  }
  if (normalizeServerState(provisioning.server_state) === 'success') {
    // CORE_PROVISIONED / MONITORING_PENDING means the agent reached monitoring.
    return {
      ...STAGE_META.monitoring,
      id: 'monitoring',
      status: 'working',
      detail: 'Agent installed. Waiting for the hub to pair with Monitoring.',
      updatedAt: provisioning.updated_at ?? null,
      attempt: null,
      retryNote: '',
      nextAction: null,
    }
  }
  if (profileStatus === 'success') {
    return {
      ...STAGE_META.monitoring,
      id: 'monitoring',
      status: 'pending',
      detail: 'Waiting for the agent install stage to complete.',
      updatedAt: provisioning.updated_at ?? null,
      attempt: null,
      retryNote: '',
      nextAction: null,
    }
  }
  return {
    ...STAGE_META.monitoring,
    id: 'monitoring',
    status: 'pending',
    detail: 'Waiting for the earlier stages to complete.',
    updatedAt: provisioning.updated_at ?? null,
    attempt: null,
    retryNote: '',
    nextAction: null,
  }
}

export function resolvePipelineStages({ device = null, logs = [], provisioning = null } = {}) {
  const profile = resolveProfileStage(provisioning)
  const authorization = resolveAuthorizationStage(provisioning, profile.status)
  const agentInstall = resolveAgentStage({ device, logs, provisioning })
  const monitoring = resolveMonitoringStage(provisioning, profile.status)
  return [profile, authorization, agentInstall, monitoring]
}
