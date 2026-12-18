import { useState, type ReactNode } from 'react'

import { Modal } from './Modal'
import { Button, Input } from './primitives'
import { t } from '../i18n/scope/system'

/**
 * ConfirmDialog — a small modal for destructive or high-impact changes.
 * `typeToConfirm` requires the exact string (e.g. project code) to be typed.
 */
export function ConfirmDialog({
  title,
  body,
  confirmLabel,
  danger,
  typeToConfirm,
  pending,
  onConfirm,
  onClose,
}: {
  title: string
  body: ReactNode
  confirmLabel: string
  danger?: boolean
  typeToConfirm?: string
  pending: boolean
  onConfirm: () => void
  onClose: () => void
}) {
  const [typed, setTyped] = useState('')
  const ready = !typeToConfirm || typed.trim() === typeToConfirm
  return (
    <Modal label={title} onClose={onClose} width="w-[440px]">
      <div className="flex flex-col gap-12">
        <h2 className="text-14 font-semibold text-primary">{title}</h2>
        <p className="text-13 text-secondary leading-relaxed max-w-reading">{body}</p>
        {typeToConfirm && (
          <Input
            value={typed}
            onChange={(e) => setTyped(e.currentTarget.value)}
            placeholder={t('type {code} to confirm', { code: typeToConfirm })}
            aria-label={t('Type the project code to confirm')}
            className="font-mono"
          />
        )}
        <div className="flex items-center gap-8 justify-end">
          <Button variant="ghost" size="sm" type="button" onClick={onClose}>
            {t('Cancel')}
          </Button>
          <Button
            variant={danger ? 'danger' : 'primary'}
            size="sm"
            type="button"
            disabled={!ready || pending}
            onClick={onConfirm}
          >
            {confirmLabel}
          </Button>
        </div>
      </div>
    </Modal>
  )
}
