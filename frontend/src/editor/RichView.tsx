// Renderiza o documento do editor como React (sem HTML cru), com destaque de código e links #123.
import { Fragment, useCallback, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { get, type Doc, type Node, type RefTicket } from '../api'
import { tamanhoArquivo } from '../util'
import { destacarAuto, LINGUAGENS, lowlight } from './extensoes'
import Lightbox, { type ImagemLightbox } from './Lightbox'
import PlanilhaViewer, { EXT_PLANILHA } from './PlanilhaViewer'

const NOME_LINGUAGEM = new Map(LINGUAGENS.filter(([v]) => v && v !== 'plaintext'))

const COR_OK = /^(#[0-9a-f]{3,8}|rgba?\([\d\s.,%]+\))$/i
const URL_ANEXO = /^\/api\/anexos\/\d+\/arquivo$/

function urlSegura(href: unknown): string | null {
  if (typeof href !== 'string') return null
  const h = href.trim()
  if (URL_ANEXO.test(h) || /^(https?:|mailto:)/i.test(h)) return h
  if (/^[\w.-]+\.[a-z]{2,}(\/|$)/i.test(h)) return 'https://' + h
  return null
}

type HastNo = { type: string; value?: string; tagName?: string; properties?: { className?: string[] }; children?: HastNo[] }

function hast(n: HastNo, k: number): ReactNode {
  if (n.type === 'text') return n.value
  const filhos = (n.children ?? []).map(hast)
  if (n.type === 'element') return <span key={k} className={(n.properties?.className ?? []).join(' ')}>{filhos}</span>
  return <Fragment key={k}>{filhos}</Fragment>
}

function codigo(texto: string, lang: string | null): ReactNode {
  try {
    const arv = lang && lowlight.registered(lang) ? lowlight.highlight(lang, texto)
      : lang === 'plaintext' ? null : destacarAuto(texto)
    if (!arv) return texto
    return (arv.children as HastNo[]).map(hast)
  } catch {
    return texto
  }
}

// Link #123: ao passar o mouse mostra o título do case (busca só na primeira vez; depois vem do cache).
function LinkRef({ projetoId, numero }: { projetoId: number; numero: number }) {
  const [dica, setDica] = useState<{ x: number; y: number } | null>(null)
  const { data, isFetched } = useQuery({
    queryKey: ['ref-ticket', projetoId, numero],
    queryFn: async () => {
      const r = await get<RefTicket[]>(`/api/projetos/${projetoId}/tickets/referencias?prefixo=${numero}&limite=1`)
      return r[0]?.numero === numero ? r[0] : null
    },
    enabled: dica !== null,
    staleTime: 60_000,
  })
  const texto = !isFetched ? 'Carregando…' : data ? data.titulo : 'Case não encontrado neste projeto'
  return (
    <>
      <Link
        className="ref-ticket"
        to={`/p/${projetoId}/t/${numero}`}
        onMouseEnter={(e) => { const r = e.currentTarget.getBoundingClientRect(); setDica({ x: r.left, y: r.bottom }) }}
        onMouseLeave={() => setDica(null)}
      >
        #{numero}
      </Link>
      {dica && createPortal(
        <span className="ref-dica" style={{ left: dica.x, top: dica.y + 6 }}>
          <b>#{numero}</b> {texto}
        </span>,
        document.body,
      )}
    </>
  )
}

function comReferencias(texto: string, projetoId: number | undefined): ReactNode {
  if (!projetoId) return texto
  const partes: ReactNode[] = []
  const re = /(^|[^\w&/])#(\d{1,7})\b/g
  let ultimo = 0
  let m: RegExpExecArray | null
  while ((m = re.exec(texto))) {
    const ini = m.index + m[1].length
    partes.push(texto.slice(ultimo, ini))
    partes.push(<LinkRef key={ini} projetoId={projetoId} numero={Number(m[2])} />)
    ultimo = ini + m[2].length + 1
  }
  if (!partes.length) return texto
  partes.push(texto.slice(ultimo))
  return partes
}

function texto(n: Node, k: number, projetoId?: number): ReactNode {
  const marks = n.marks ?? []
  const temCodigoOuLink = marks.some((m) => m.type === 'code' || m.type === 'link')
  let el: ReactNode = temCodigoOuLink ? n.text : comReferencias(n.text ?? '', projetoId)
  for (const m of marks) {
    switch (m.type) {
      case 'bold': el = <strong>{el}</strong>; break
      case 'italic': el = <em>{el}</em>; break
      case 'underline': el = <u>{el}</u>; break
      case 'strike': el = <s>{el}</s>; break
      case 'code': el = <code>{el}</code>; break
      case 'textStyle': {
        const cor = m.attrs?.color
        if (typeof cor === 'string' && COR_OK.test(cor)) el = <span style={{ color: cor }}>{el}</span>
        break
      }
      case 'link': {
        const href = urlSegura(m.attrs?.href)
        if (href) el = <a href={href} target="_blank" rel="noopener noreferrer">{el}</a>
        break
      }
    }
  }
  return <Fragment key={k}>{el}</Fragment>
}

interface Ctx {
  projetoId?: number
  proximaTarefa: number   // posição da próxima caixa, em ordem de leitura (igual ao servidor)
  onTarefa?: (indice: number, feito: boolean) => void
  imagens: ImagemLightbox[]
  abrirImagem: (indice: number) => void
  abrirPlanilha: (p: { id: number; nome: string }) => void
}

function no(n: Node, k: number, ctx: Ctx): ReactNode {
  const filhos = () => (n.content ?? []).map((f, i) => no(f, i, ctx))
  const a = n.attrs ?? {}
  switch (n.type) {
    case 'text': return texto(n, k, ctx.projetoId)
    case 'paragraph': return <p key={k}>{filhos()}</p>
    case 'heading': return a.level === 3 ? <h3 key={k}>{filhos()}</h3> : <h2 key={k}>{filhos()}</h2>
    case 'bulletList': return <ul key={k}>{filhos()}</ul>
    case 'orderedList': return <ol key={k} start={Number(a.start) || 1}>{filhos()}</ol>
    case 'listItem': return <li key={k}>{filhos()}</li>
    case 'taskList': return <ul key={k} className="rt-tarefas">{filhos()}</ul>
    case 'taskItem': {
      const indice = ctx.proximaTarefa++
      const feito = a.checked === true
      const onTarefa = ctx.onTarefa
      return (
        <li key={k} className={feito ? 'rt-tarefa feita' : 'rt-tarefa'}>
          <input type="checkbox" checked={feito} disabled={!onTarefa}
                 title={onTarefa ? (feito ? 'Desmarcar' : 'Marcar como feito') : undefined}
                 onChange={(e) => onTarefa?.(indice, e.target.checked)} />
          <div>{filhos()}</div>
        </li>
      )
    }
    case 'blockquote': return <blockquote key={k}>{filhos()}</blockquote>
    case 'hardBreak': return <br key={k} />
    case 'horizontalRule': return <hr key={k} />
    case 'codeBlock': {
      const t = (n.content ?? []).map((c) => c.text ?? '').join('')
      const lang = typeof a.language === 'string' ? a.language : null
      return (
        <pre key={k} data-lang={lang ? NOME_LINGUAGEM.get(lang) ?? lang : undefined}><code className="hljs">{codigo(t, lang)}</code></pre>
      )
    }
    case 'image': {
      const src = urlSegura(a.src)
      if (!src) return null
      const indice = ctx.imagens.push({ src, alt: a.alt ?? '' }) - 1
      // miniatura limitada pelo CSS; clique abre o visualizador (Ctrl/meio-clique ainda abre em nova aba)
      return (
        <a key={k} href={src} target="_blank" rel="noopener noreferrer" className="rt-img-link"
           title="Clique para ampliar"
           onClick={(e) => {
             if (e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return
             e.preventDefault()
             ctx.abrirImagem(indice)
           }}>
          <img src={src} alt={a.alt ?? ''} loading="lazy" />
        </a>
      )
    }
    case 'video': {
      const src = urlSegura(a.src)
      if (!src) return null
      return (
        <figure key={k} className="rt-video-box">
          <video className="rt-video" src={src} controls preload="metadata" />
          <figcaption>
            🎬 {a.nome ?? 'vídeo'} · <a href={`${src}?download=1`}>baixar</a>
          </figcaption>
        </figure>
      )
    }
    case 'arquivo': {
      const src = urlSegura(a.src)
      if (!src) return null
      return (
        <a key={k} className="rt-arquivo" href={`${src}?download=1`}>
          <span className="rt-arquivo-icone">📎</span>
          <span className="rt-arquivo-nome">{a.nome}</span>
          {a.tamanho ? <span className="rt-arquivo-tam">{tamanhoArquivo(a.tamanho)}</span> : null}
          {src.startsWith('/api/') && /pdf/i.test(a.mime ?? '') && (
            <span className="rt-arquivo-abrir" onClick={(e) => { e.preventDefault(); window.open(src, '_blank') }}>
              abrir
            </span>
          )}
          {URL_ANEXO.test(src) && EXT_PLANILHA.test(a.nome ?? '') && (
            <span className="rt-arquivo-abrir" title="Ver a planilha aqui, sem baixar"
                  onClick={(e) => {
                    e.preventDefault()
                    e.stopPropagation()
                    ctx.abrirPlanilha({ id: Number(src.split('/')[3]), nome: a.nome ?? 'planilha' })
                  }}>
              visualizar
            </span>
          )}
        </a>
      )
    }
    default: return <Fragment key={k}>{filhos()}</Fragment>
  }
}

export default function RichView({ doc, projetoId, onTarefa }: {
  doc: Doc | null | undefined
  projetoId?: number
  /** Se informado, as caixas de tarefa ficam clicáveis. */
  onTarefa?: (indice: number, feito: boolean) => void
}) {
  const [aberta, setAberta] = useState<number | null>(null)
  const [planilha, setPlanilha] = useState<{ id: number; nome: string } | null>(null)
  const fecharPlanilha = useCallback(() => setPlanilha(null), [])
  if (!doc?.content?.length) return null
  const ctx: Ctx = { projetoId, proximaTarefa: 0, onTarefa, imagens: [], abrirImagem: setAberta, abrirPlanilha: setPlanilha }
  const conteudo = doc.content.map((n, i) => no(n, i, ctx))
  return (
    <div className="rt rt-view">
      {conteudo}
      {aberta !== null && <Lightbox imagens={ctx.imagens} inicial={aberta} onFechar={() => setAberta(null)} />}
      {planilha && <PlanilhaViewer anexoId={planilha.id} nome={planilha.nome} onFechar={fecharPlanilha} />}
    </div>
  )
}
