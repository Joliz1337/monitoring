import { useCallback, useState } from 'react'

/** Набор раскрытых строк списка: живёт, пока смонтирован компонент, и не запоминается. */
export function useToggleSet<T>() {
  const [items, setItems] = useState<ReadonlySet<T>>(() => new Set())

  const toggle = useCallback((item: T) => {
    setItems(prev => {
      const next = new Set(prev)
      if (!next.delete(item)) next.add(item)
      return next
    })
  }, [])

  return [items, toggle] as const
}
