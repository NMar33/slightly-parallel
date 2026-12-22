import { useState } from 'react'
import { DELIVERY, deliveryHint, deliveryLabel, useSendMessage, whyWaiting, type Delivery } from '../../lib/messages'
import { Modal } from '../../components/Modal'
import { PillGroup } from '../../components/PillGroup'
import { Button } from '../../components/primitives/Button'
import { FIELD, FIELD_LABEL } from '../../components/ui'
import { t } from '../../i18n/scope/aqua'
import { label } from './Display'
import type { Option } from './view'

/** A message from the operator to one agent. It opens with a draft and sends only what is on screen. */
export function MessageAgent({ to, title, draft = '', close }: { to: Option; title: string; draft?: string; close: () => void }) {
  const [text, write] = useState(draft)
  const [delivery, choose] = useState<Delivery>('normal')
  const send = useSendMessage(to.id)
  const sent = send.data
  return <Modal label={title} onClose={() => { if (!send.isPending) close() }} width="w-[560px]" isolateKeys>
    <form className="flex flex-col gap-12 text-13" onSubmit={event => {
      event.preventDefault()
      if (text.trim() && !send.isPending) send.mutate({ text, delivery })
    }}>
      <h2>{title} · {to.name}</h2>
      {sent ? <div role="status">
        <p>{sent.delivered_via ? label('delivered') : label('sent') + ' · ' + whyWaiting(delivery, sent.message.wait_reason || 'pending')}</p>
        <code className="text-11 text-tertiary">{sent.message.id}</code>
      </div> : <>
        <label className={FIELD_LABEL}>{t('Message')}
          <textarea className={FIELD} rows={4} value={text} disabled={send.isPending} onChange={e => write(e.target.value)} /></label>
        <PillGroup label={t('Delivery')} value={delivery} clearable={false} disabled={send.isPending} wrap
          options={DELIVERY.map(mode => [mode, deliveryLabel(mode)])} onChange={mode => choose(mode as Delivery)} />
        <p>{deliveryHint(delivery)}</p>
        {send.error && <p role="alert">{send.error.message}</p>}
        <Button type="submit" variant="primary" className="self-start" disabled={!text.trim() || send.isPending}>{t('Send')}</Button>
      </>}
      <Button disabled={send.isPending} onClick={close}>{t('Close')}</Button>
    </form>
  </Modal>
}
