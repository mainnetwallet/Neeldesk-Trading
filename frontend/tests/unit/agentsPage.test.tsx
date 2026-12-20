import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, fireEvent, within } from '@testing-library/react';
import { AgentsPage } from '../../src/pages/AgentsPage';
import { api } from '../../src/api/client';
import { mockAgents } from '../../src/api/mockFixtures';

/**
 * Agents page: one card per agent with its live status, a newest-first activity feed,
 * click-to-filter, and a stale marker (not a blank page) when polling fails.
 */
describe('AgentsPage', () => {
  beforeEach(() => {
    vi.spyOn(api, 'agents').mockResolvedValue(mockAgents());
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('shows every agent with its status and what the working ones are doing', async () => {
    render(<AgentsPage onNavigate={() => undefined} />);
    await waitFor(() => expect(screen.getByTestId('agent-card-technical')).toBeTruthy());

    expect(screen.getAllByTestId(/^agent-card-/)).toHaveLength(11);
    const technical = screen.getByTestId('agent-card-technical');
    expect(technical.getAttribute('data-status')).toBe('working');
    expect(within(technical).getByText(/technical on BTCUSDT/)).toBeTruthy();
    expect(screen.getByTestId('agent-card-critic').getAttribute('data-status')).toBe('error');
    expect(screen.getByTestId('agent-card-bull').getAttribute('data-status')).toBe('idle');
  });

  it('shows who an agent is waiting for while a teammate answers', async () => {
    render(<AgentsPage onNavigate={() => undefined} />);
    await waitFor(() => expect(screen.getByTestId('agent-card-head_trader')).toBeTruthy());

    const chair = screen.getByTestId('agent-card-head_trader');
    expect(chair.getAttribute('data-status')).toBe('waiting');
    expect(within(chair).getByTestId('agent-waiting-head_trader').textContent).toMatch(
      /Waiting for Bull Advocate, Bear Advocate/,
    );
    expect(screen.getByText(/2 working · 1 waiting · 11 on the desk/)).toBeTruthy();
    // The teammates it waits for are still shown as their own cards.
    expect(screen.getByTestId('agent-card-bull').getAttribute('data-status')).toBe('idle');
  });

  it('filters the activity feed to one agent and back', async () => {
    render(<AgentsPage onNavigate={() => undefined} />);
    await waitFor(() => expect(screen.getByTestId('agent-card-critic')).toBeTruthy());

    const total = screen.getAllByTestId(/^agent-event-/).length;
    expect(total).toBeGreaterThan(1);

    fireEvent.click(screen.getByTestId('agent-card-critic'));
    const filtered = screen.getAllByTestId(/^agent-event-/);
    expect(filtered).toHaveLength(1);
    expect(filtered[0].getAttribute('data-kind')).toBe('error');

    fireEvent.click(screen.getByTestId('agents-show-all'));
    expect(screen.getAllByTestId(/^agent-event-/)).toHaveLength(total);
  });

  it('opens the meeting an event belongs to', async () => {
    const onNavigate = vi.fn();
    render(<AgentsPage onNavigate={onNavigate} />);
    await waitFor(() => expect(screen.getAllByText('open meeting').length).toBeGreaterThan(0));
    fireEvent.click(screen.getAllByText('open meeting')[0]);
    expect(onNavigate).toHaveBeenCalledWith('meetings', expect.stringMatching(/^mtg_/));
  });

  it('shows an error with retry when the first load fails', async () => {
    vi.spyOn(api, 'agents').mockRejectedValue(new Error('boom'));
    render(<AgentsPage onNavigate={() => undefined} />);
    await waitFor(() => expect(screen.getAllByText(/boom/).length).toBeGreaterThan(0));
    expect(screen.queryByTestId(/^agent-card-/)).toBeNull();
  });
});
