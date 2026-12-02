import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import {
  QuoteRecipientEmailField,
  type RecipientEmailValue,
} from '@/components/quotes/QuoteRecipientEmailField'

const mocks = vi.hoisted(() => ({
  searchTifluxRequestors: vi.fn(),
}))

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      searchTifluxRequestors: mocks.searchTifluxRequestors,
    },
  }
})

function Harness({
  initial = { email: '', recipientName: null, recipientTifluxId: null },
}: {
  initial?: RecipientEmailValue
}) {
  const [value, setValue] = useState(initial)
  return (
    <QuoteRecipientEmailField
      clientId={10}
      canEdit
      email={value.email}
      recipientName={value.recipientName ?? ''}
      recipientTifluxId={value.recipientTifluxId}
      onChange={setValue}
    />
  )
}

function renderField(initial?: RecipientEmailValue) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <Harness initial={initial} />
    </QueryClientProvider>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('QuoteRecipientEmailField', () => {
  it('fills the contact name when a TiFlux requestor is selected', async () => {
    mocks.searchTifluxRequestors.mockResolvedValue({
      query: 'ana',
      contacts: [
        { id: 77, name: 'Ana Silva', email: 'ana@example.com', phone: null, scope: 'company' },
      ],
    })
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    renderField()
    await user.type(screen.getByRole('combobox'), 'ana')
    await user.click(await screen.findByRole('option', { name: /Ana Silva/ }))
    expect(screen.getByRole('combobox')).toHaveValue('ana@example.com')
    expect(screen.getByText('Cadastrado no TiFlux: Ana Silva')).toBeInTheDocument()
  })

  it('clears the contact name when the email is edited', async () => {
    mocks.searchTifluxRequestors.mockResolvedValue({ query: '', contacts: [] })
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    renderField({
      email: 'ana@example.com',
      recipientName: 'Ana Silva',
      recipientTifluxId: 77,
    })
    const input = screen.getByRole('combobox')
    await user.type(input, 'x')
    expect(screen.queryByText('Cadastrado no TiFlux: Ana Silva')).not.toBeInTheDocument()
    expect(
      screen.getByText('Não cadastrado no TiFlux; a mensagem usará o e-mail'),
    ).toBeInTheDocument()
  })

  it('keeps the name null when the user does not select a contact', async () => {
    mocks.searchTifluxRequestors.mockResolvedValue({ query: 'livre', contacts: [] })
    const user = userEvent.setup({ pointerEventsCheck: 0 })
    renderField()
    await user.type(screen.getByRole('combobox'), 'livre@example.com')
    await waitFor(() =>
      expect(
        screen.getByText('Não cadastrado no TiFlux; a mensagem usará o e-mail'),
      ).toBeInTheDocument(),
    )
    expect(screen.queryByText(/Cadastrado no TiFlux/)).not.toBeInTheDocument()
  })
})
