import type { QuoteSubmitBody } from '@/api/client'

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/

export type QuoteMailFieldErrors = {
  to: string
  message: string
  ticket: string
}

export function validateQuoteMail(input: {
  to: string
  message: string
  hasTicket: boolean
  ticketNumber: string
  createTicket: boolean
}): { body: QuoteSubmitBody | null; errors: QuoteMailFieldErrors } {
  const to = input.to.trim().toLowerCase()
  const message = input.message.trim()
  const ticketNumber = input.ticketNumber.trim()
  const errors: QuoteMailFieldErrors = { to: '', message: '', ticket: '' }
  if (!EMAIL_RE.test(to)) errors.to = 'Informe um e-mail válido.'
  if (message.length > 5000) errors.message = 'Mensagem acima de 5000 caracteres.'
  if (!input.hasTicket && !input.createTicket && !ticketNumber) {
    errors.ticket = 'Informe o número do chamado ou crie um novo.'
  }
  const invalid = Object.values(errors).some(Boolean)
  const body: QuoteSubmitBody = { to, message }
  if (!input.hasTicket) {
    if (input.createTicket) body.create_ticket = true
    else if (ticketNumber) body.ticket_number = ticketNumber
  }
  return { body: invalid ? null : body, errors }
}
