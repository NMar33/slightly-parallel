import type { ReactNode } from 'react'

export function SportField({ label, error, children }: { label: string; error: ReactNode; children: ReactNode }) {
  return <div className="flex min-w-0 max-w-full flex-col gap-2">
    <label className="flex flex-col gap-2">{label}{children}</label>
    {error}
  </div>
}
