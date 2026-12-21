function localTime(seconds) {
  return new Date(seconds * 1000).toLocaleString('ru-RU')
}

export default function ProbeTimes({ run }) {
  if (run.state !== 'reconcile' || !run.next_probe) return null
  return (
    <div className="text-sm tabular-nums">
      <p>Последняя попытка — {localTime(run.last_probe)}</p>
      <p>Следующая попытка — {localTime(run.next_probe)}</p>
    </div>
  )
}
