// Sugestões ao digitar #número no editor: lista os cases do projeto cujo número começa com o que já foi
// digitado. Clique, Enter ou Tab completam (ex.: "#16" -> "#1646 "); setas navegam; Esc fecha.
import { useEffect, useState, type MutableRefObject } from 'react'
import { createPortal } from 'react-dom'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { useEditorState, type Editor } from '@tiptap/react'
import { get, STATUS_NOME, type RefTicket, type Status } from '../api'

interface Alvo { de: number; ate: number; termo: string }

/** Teclas que o editor repassa para a lista enquanto ela está aberta (true = a lista tratou). */
export type TeclaSugestao = (e: KeyboardEvent) => boolean

// "#" + dígitos logo antes do cursor, em texto normal (não em código nem em link).
// Antes do "#" precisa vir início da linha ou algo que não seja letra/número (evita "abc#12" e "16#FF").
function alvoNoCursor(editor: Editor): Alvo | null {
  const { selection } = editor.state
  if (!selection.empty) return null
  const $p = selection.$from
  if ($p.parent.type.spec.code || editor.isActive('code') || editor.isActive('link')) return null
  const antes = $p.parent.textBetween(0, $p.parentOffset, undefined, '￼')
  const m = /(^|[^\w&/#])#(\d{0,7})$/.exec(antes)
  if (!m) return null
  return { de: selection.from - m[2].length - 1, ate: selection.from, termo: m[2] }
}

export default function SugestoesRef({ editor, projetoId, tecla }: {
  editor: Editor
  projetoId: number
  tecla: MutableRefObject<TeclaSugestao | null>
}) {
  const alvo = useEditorState({ editor, selector: ({ editor: e }) => (e.isFocused ? alvoNoCursor(e) : null) })
  const [fechadaEm, setFechadaEm] = useState<number | null>(null)   // Esc: não reabre no mesmo "#"
  const [indice, setIndice] = useState(0)
  useEffect(() => setIndice(0), [alvo?.termo])
  useEffect(() => { if (!alvo) setFechadaEm(null) }, [alvo])

  const ativo = !!alvo && alvo.de !== fechadaEm
  const { data: itens = [], isFetched } = useQuery({
    queryKey: ['referencias', projetoId, alvo?.termo ?? ''],
    queryFn: () => get<RefTicket[]>(`/api/projetos/${projetoId}/tickets/referencias?prefixo=${alvo?.termo ?? ''}`),
    enabled: ativo,
    staleTime: 30_000,
    placeholderData: keepPreviousData,
  })

  const escolher = (n: number) => {
    if (!alvo) return
    editor.chain().focus().insertContentAt({ from: alvo.de, to: alvo.ate }, `#${n} `).run()
  }

  // teclas: o editor pergunta antes de tratar Enter/Tab/setas/Esc
  tecla.current = ativo && itens.length
    ? (e) => {
        if (e.key === 'ArrowDown') { setIndice((i) => (i + 1) % itens.length); return true }
        if (e.key === 'ArrowUp') { setIndice((i) => (i - 1 + itens.length) % itens.length); return true }
        if ((e.key === 'Enter' || e.key === 'Tab') && !e.shiftKey && !e.ctrlKey && !e.metaKey) {
          escolher(itens[Math.min(indice, itens.length - 1)].numero)
          return true
        }
        if (e.key === 'Escape') { setFechadaEm(alvo!.de); return true }
        return false
      }
    : null

  if (!ativo) return null
  const vazio = isFetched && itens.length === 0
  if (!itens.length && !vazio) return null
  if (vazio && !alvo.termo) return null

  const pos = editor.view.coordsAtPos(alvo.de)
  return createPortal(
    <div className="ref-sugestoes" style={{ top: pos.bottom + 4, left: pos.left }} onMouseDown={(e) => e.preventDefault()}>
      {vazio ? (
        <div className="ref-sugestoes-vazio">Nenhum case #{alvo.termo}… neste projeto</div>
      ) : itens.map((t, i) => (
        <button
          key={t.numero}
          className={'ref-sugestao' + (i === indice ? ' ativa' : '')}
          onMouseEnter={() => setIndice(i)}
          onClick={() => escolher(t.numero)}
        >
          <span className="ref-sugestao-num">#{t.numero}</span>
          <span className="ref-sugestao-titulo">{t.titulo}</span>
          <span className={`ref-sugestao-status st-${t.status}`} title={STATUS_NOME[t.status as Status]} />
        </button>
      ))}
    </div>,
    document.body,
  )
}
