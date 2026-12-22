import { PillGroup } from '../../components/PillGroup'
import { FIELD, FIELD_GRID, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import type { TeamView } from './view'

const fields = {
  purpose: t('Purpose'),
  sender_instruction: t('Sender instruction'),
  receiver_instruction: t('Receiver instruction'),
  expected_result: t('Expected result'),
}

export const blankRule = {
  purpose: '', sender_instruction: '', receiver_instruction: '', expected_result: '',
  max_rounds: '', trigger: 'manual', escalation_hub_id: '',
}

type Rule = typeof blankRule
export function rulesForSave(rule: Rule) {
  return {
    ...rule, max_rounds: rule.max_rounds ? Number(rule.max_rounds) : undefined,
    escalation_hub_id: rule.escalation_hub_id || undefined,
  }
}

export function validRule(rule: Rule) {
  const limit = Number(rule.max_rounds)
  return Object.keys(fields).every(k => rule[k as keyof Rule].trim()) &&
    (!rule.max_rounds || (Number.isSafeInteger(limit) && limit > 0))
}

export function RuleFields({ team, rule, change }: {
  team: TeamView; rule: Rule; change: (next: Rule) => void
}) {
  return <>
    {Object.entries(fields).map(([key, label]) =>
      <label key={key} className={FIELD_LABEL}>{label}
        <input className={FIELD} value={rule[key as keyof Rule]}
          onChange={e => change({ ...rule, [key]: e.target.value })} />
      </label>)}
    <PillGroup label={t('Trigger')} value={rule.trigger} clearable={false}
      options={[[ 'manual', t('Manual') ], [ 'ready', t('When ready') ]]}
      onChange={trigger => change({ ...rule, trigger })} />
    <div className={FIELD_GRID}>
      <label className={FIELD_LABEL}>{t('Round limit')}
        <input className={FIELD} type="number" min="1" value={rule.max_rounds}
          onChange={e => change({ ...rule, max_rounds: e.target.value })} />
      </label>
    </div>
    <PillGroup label={t('Escalate to')} value={rule.escalation_hub_id} wrap
      options={team.hubs.map(h => [h.id, h.name])}
      onChange={id => change({ ...rule, escalation_hub_id: id })} />
  </>
}
