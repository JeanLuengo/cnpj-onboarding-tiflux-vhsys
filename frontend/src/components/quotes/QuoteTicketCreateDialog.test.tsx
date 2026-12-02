import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { QuoteTicketCreateDialog } from '@/components/quotes/QuoteTicketCreateDialog'
import { makeQuote } from '@/test/quoteFixture'

const mocks = vi.hoisted(() => ({
  getQuoteTicketDefaults: vi.fn(),
  createQuoteTicket: vi.fn(),
}))

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      getQuoteTicketDefaults: mocks.getQuoteTicketDefaults,
      createQuoteTicket: mocks.createQuoteTicket,
    },
  }
})

function renderDialog(quote = makeQuote({ id: 14, tiflux_client_id: 10001, title: 'Backup' })) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <QuoteTicketCreateDialog quote={quote} open onOpenChange={() => undefined} />
    </QueryClientProvider>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('QuoteTicketCreateDialog', () => {
  it('prefills comercial desk fields and creates ticket', async () => {
    mocks.getQuoteTicketDefaults.mockResolvedValue({
      desk_id: 10003,
      desk_name: 'Comercial',
      client_id: 10001,
      client_name: 'BCS',
      title: 'Backup',
      description: 'Orçamento M14',
      priorities: [{ id: 11, name: 'Baixa' }],
      default_priority_id: 11,
      requestors: [{ id: 77, name: 'Ana', email: 'ana@example.com' }],
      default_requestor_id: 77,
    })
    mocks.createQuoteTicket.mockResolvedValue(
      makeQuote({ id: 14, tiflux_ticket_number: '70002', ticket_link_status: 'novo' }),
    )
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    renderDialog()
    expect(await screen.findByDisplayValue('Backup')).toBeInTheDocument()
    expect(screen.getByDisplayValue(/Comercial/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Criar e vincular' }))
    await waitFor(() =>
      expect(mocks.createQuoteTicket).toHaveBeenCalledWith(
        14,
        expect.objectContaining({
          title: 'Backup',
          priority_id: 11,
          requestor_id: 77,
        }),
      ),
    )
  })

  it('filters requestor by text', async () => {
    mocks.getQuoteTicketDefaults.mockResolvedValue({
      desk_id: 10003,
      desk_name: 'Comercial',
      client_id: 10001,
      client_name: 'BCS',
      title: 'Backup',
      description: 'Orçamento M14',
      priorities: [{ id: 11, name: 'Baixa' }],
      default_priority_id: 11,
      requestors: [
        { id: 77, name: 'Ana', email: 'ana@example.com' },
        { id: 88, name: 'Bruno', email: 'bruno@example.com' },
      ],
      default_requestor_id: 77,
    })
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    renderDialog()
    expect(await screen.findByLabelText('Solicitante')).toBeInTheDocument()
    expect(screen.queryByLabelText('Catálogo')).not.toBeInTheDocument()
    await user.click(screen.getByLabelText('Solicitante'))
    await user.type(screen.getByLabelText('Solicitante'), 'Bru')
    expect(screen.queryByRole('option', { name: 'Ana' })).not.toBeInTheDocument()
    expect(screen.getByRole('option', { name: 'Bruno' })).toBeInTheDocument()
  })

  it('asks for client when quote has no tiflux_client_id', async () => {
    renderDialog(makeQuote({ id: 14, tiflux_client_id: null }))
    expect(
      await screen.findByText(/Orçamento sem cliente TiFlux/i),
    ).toBeInTheDocument()
    expect(mocks.getQuoteTicketDefaults).not.toHaveBeenCalled()
  })
})
