/** 品牌标志：三层叠放的记忆层，越往下越完整。 */
export function BrandMark() {
  return (
    <svg className="brand-mark" viewBox="0 0 28 28" aria-hidden="true" focusable="false">
      <path d="M14 3.5 24.5 9 14 14.5 3.5 9Z" fill="var(--accent)" />
      <path
        d="M3.5 14 14 19.5 24.5 14"
        fill="none"
        stroke="var(--accent)"
        strokeWidth="2"
        strokeLinejoin="round"
        opacity="0.55"
      />
      <path
        d="M3.5 19 14 24.5 24.5 19"
        fill="none"
        stroke="var(--accent)"
        strokeWidth="2"
        strokeLinejoin="round"
        opacity="0.28"
      />
    </svg>
  )
}
