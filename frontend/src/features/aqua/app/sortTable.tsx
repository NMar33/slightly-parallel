/**
 * The window's sortable tables (the limit panel's terminals, the resources
 * panel's usage): one cell class and one heading. A heading is a button
 * with the column's name and, on the sorted column, an arrow; `aria-sort`
 * says the order. `extra` stands after the button (a hint's icon).
 */

import type { ReactNode } from 'react'
import { ArrowDown, ArrowUp } from 'lucide-react'

/** A cell of a window table, head or body. */
export const TABLE_CELL = 'whitespace-nowrap border-b border-border-subtle px-8 py-4'

export function SortHeading({ name, order, onSort, align = 'left', title, extra }: {
  name: string
  /** The column's order when the table is sorted by it; undefined when not. */
  order?: 'ascending' | 'descending'
  onSort: () => void
  /** Numbers stand to the right. */
  align?: 'left' | 'right'
  title?: string
  extra?: ReactNode
}) {
  return (
    <th scope="col" className={TABLE_CELL + (align === 'left' ? ' text-left' : ' text-right')} title={title} aria-sort={order}>
      <span className={align === 'left' ? 'flex items-center gap-4' : 'flex items-center justify-end gap-4'}>
        <button type="button" className="aq-btn" onClick={onSort}>{name}
          {order && (order === 'descending' ? <ArrowDown size={11} /> : <ArrowUp size={11} />)}
        </button>
        {extra}
      </span>
    </th>
  )
}
