<script setup>
import { computed } from 'vue'
import { RouterLink } from 'vue-router'

// Presentational pipeline stepper. All state comes from the `stages` prop,
// resolved by src/utils/deploymentPipeline.mjs from data the backend actually
// reported. This component invents nothing: a stage without a data source is
// rendered as "No data yet" with the reason the resolver attached to it.
const props = defineProps({
  stages: { type: Array, required: true },
  loading: { type: Boolean, default: false },
  error: { type: String, default: '' },
})

const doneCount = computed(() => props.stages.filter((stage) => stage.status === 'success').length)
const hasSignal = computed(() => props.stages.some((stage) => stage.status !== 'unknown'))

const stateLabel = (status) => ({
  success: 'Complete',
  working: 'In progress',
  failed: 'Failed',
  pending: 'Waiting',
  unknown: 'No data yet',
})[status] || 'No data yet'

const markerText = (stage, index) => {
  if (stage.status === 'success') return '✓'
  if (stage.status === 'failed') return '!'
  if (stage.status === 'unknown') return '?'
  return String(index + 1)
}

const formatTime = (value) => {
  if (!value || Number.isNaN(Date.parse(value))) return ''
  return new Date(value).toLocaleString()
}
</script>

<template>
  <article class="control-card pipeline-card">
    <h3>Deployment pipeline</h3>
    <p v-if="hasSignal" class="pipeline-summary">{{ doneCount }} of {{ stages.length }} stages complete.</p>
    <p v-else class="pipeline-summary">No pipeline data reported yet. Stages without a data source show “No data yet” instead of a guessed state.</p>
    <ol class="pipeline-steps" aria-label="Deployment pipeline stages">
      <li
        v-for="(stage, index) in stages"
        :key="stage.id"
        class="pipeline-step"
        :data-status="stage.status"
      >
        <span class="pipeline-marker" :data-status="stage.status" aria-hidden="true">
          <span v-if="stage.status === 'working'" class="pipeline-spinner" />
          <span v-else>{{ markerText(stage, index) }}</span>
        </span>
        <div class="pipeline-body">
          <p class="pipeline-title">
            <strong>{{ index + 1 }}. {{ stage.title }}</strong>
            <span class="pipeline-state" :data-status="stage.status">{{ stateLabel(stage.status) }}</span>
          </p>
          <p class="pipeline-description">{{ stage.description }}</p>
          <p v-if="stage.detail" class="pipeline-detail">{{ stage.detail }}</p>
          <p v-if="stage.attempt" class="pipeline-attempt">Attempt {{ stage.attempt }}.</p>
          <p v-if="stage.retryNote" class="pipeline-retry">{{ stage.retryNote }}</p>
          <RouterLink v-if="stage.nextAction" :to="stage.nextAction.to">{{ stage.nextAction.label }}</RouterLink>
          <p v-if="stage.updatedAt && formatTime(stage.updatedAt)" class="pipeline-time">{{ formatTime(stage.updatedAt) }}</p>
        </div>
      </li>
    </ol>
    <p v-if="loading" role="status">Updating pipeline…</p>
    <p v-if="error" role="alert">Could not update pipeline: {{ error }}. Use Refresh device to retry.</p>
  </article>
</template>

<style scoped>
.pipeline-card { margin-top: 1rem; }
.pipeline-summary { color: #94a3b8; }
.pipeline-steps {
  list-style: none;
  margin: 1rem 0 0;
  padding: 0;
}
.pipeline-step {
  display: flex;
  gap: 0.9rem;
  padding: 0.9rem 0;
  border-top: 1px solid #64748b55;
}
.pipeline-step:first-child { border-top: 0; padding-top: 0.2rem; }
.pipeline-marker {
  flex: 0 0 auto;
  width: 2rem;
  height: 2rem;
  border-radius: 50%;
  display: grid;
  place-items: center;
  font-weight: 800;
  font-size: 0.85rem;
  border: 2px solid #64748b;
  color: #94a3b8;
  background: transparent;
}
.pipeline-marker[data-status="success"] {
  background: #38bdf8;
  border-color: #38bdf8;
  color: #04121f;
}
.pipeline-marker[data-status="working"] {
  border-color: #38bdf8;
  color: #38bdf8;
}
.pipeline-marker[data-status="failed"] {
  border-color: #ef4444;
  color: #fca5a5;
}
.pipeline-marker[data-status="unknown"] {
  border-style: dashed;
}
.pipeline-spinner {
  width: 1rem;
  height: 1rem;
  border-radius: 50%;
  border: 2px solid rgba(56, 189, 248, 0.25);
  border-top-color: #38bdf8;
  animation: pipeline-spin 1s linear infinite;
}
@keyframes pipeline-spin {
  to { transform: rotate(360deg); }
}
.pipeline-body { min-width: 0; }
.pipeline-title {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.5rem;
  margin-bottom: 0.15rem;
}
.pipeline-state {
  font-size: 0.7rem;
  font-weight: 700;
  letter-spacing: 0.03em;
  text-transform: uppercase;
  color: #94a3b8;
}
.pipeline-state[data-status="success"] { color: #38bdf8; }
.pipeline-state[data-status="failed"] { color: #fca5a5; }
.pipeline-state[data-status="working"] { color: #38bdf8; }
.pipeline-description { color: #94a3b8; margin-bottom: 0.3rem; }
.pipeline-detail { margin-bottom: 0.3rem; overflow-wrap: anywhere; }
.pipeline-attempt { margin-bottom: 0.3rem; color: #94a3b8; }
.pipeline-retry { margin-bottom: 0.3rem; color: #bae6fd; }
.pipeline-time { color: #64748b; font-size: 0.8rem; margin-bottom: 0; }
</style>
