import { describe, expect, it } from 'vitest'
import { validateQuoteMail } from './quoteMail'

describe('validateQuoteMail', () => {
  it('aceita para e mensagem vazia quando já há ticket', () => {
    const result = validateQuoteMail({
      to: 'Ana@example.com',
      message: '',
      hasTicket: true,
      ticketNumber: '',
      createTicket: false,
    })
    expect(result.body).toEqual({ to: 'ana@example.com', message: '' })
    expect(result.errors).toEqual({ to: '', message: '', ticket: '' })
  })

  it('exige vincular ou criar quando não há ticket', () => {
    const empty = validateQuoteMail({
      to: '',
      message: 'x'.repeat(5001),
      hasTicket: false,
      ticketNumber: '',
      createTicket: false,
    })
    expect(empty.body).toBeNull()
    expect(empty.errors.to).toMatch(/e-mail/i)
    expect(empty.errors.message).toMatch(/5000/)
    expect(empty.errors.ticket).toMatch(/chamado/i)

    const create = validateQuoteMail({
      to: 'a@example.com',
      message: '',
      hasTicket: false,
      ticketNumber: '',
      createTicket: true,
    })
    expect(create.body).toEqual({
      to: 'a@example.com',
      message: '',
      create_ticket: true,
    })
  })
})
