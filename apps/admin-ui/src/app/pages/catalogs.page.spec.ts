import { TestBed } from '@angular/core/testing';
import { of } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminPromotion,
  AdminPromotionPage,
  CreateAdminPromotionRequest,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { CatalogsPage } from './catalogs.page';

const PROMOTION: AdminPromotion = {
  tenant_id: 'tenant-a',
  promotion_id: 'promo-welcome',
  eligible_countries: ['PL', 'DE'],
  presentations: [
    { language: 'ru', name: 'Приветственный бонус', description: 'Для новых игроков.' },
  ],
  enabled: true,
  active_from: '2026-08-17T12:00:00Z',
  active_until: null,
  revision: 1,
};

const PAGE: AdminPromotionPage = {
  tenant_id: 'tenant-a',
  items: [PROMOTION],
  next_after_promotion_id: null,
};

function form(overrides: Partial<CatalogsPage['form']> = {}): CatalogsPage['form'] {
  return {
    promotionId: 'promo-summer',
    countries: 'pl, de',
    language: 'ru',
    name: 'Летняя акция',
    description: 'Описание акции.',
    enabled: true,
    activeFrom: '2026-09-01T10:00',
    activeUntil: '',
    ...overrides,
  };
}

describe('CatalogsPage', () => {
  const listPromotions = vi.fn((_cursor: string | null) => of(PAGE));
  const createPromotion = vi.fn((_payload: CreateAdminPromotionRequest) => of(PROMOTION));
  const setPromotionEnabled = vi.fn((_id: string, enabled: boolean) =>
    of({ ...PROMOTION, enabled, revision: 2 }),
  );

  function configured(): CatalogsPage {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(CatalogsPage);
    fixture.detectChanges();
    return fixture.componentInstance;
  }

  beforeEach(() => {
    listPromotions.mockClear();
    createPromotion.mockClear();
    setPromotionEnabled.mockClear();
    TestBed.configureTestingModule({
      imports: [CatalogsPage],
      providers: [
        {
          provide: AdminApiService,
          useValue: { listPromotions, createPromotion, setPromotionEnabled },
        },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('loads the exact tenant page on first render', () => {
    const page = configured();

    expect(listPromotions).toHaveBeenCalledWith(null);
    expect(page.promotions()).toEqual([PROMOTION]);
  });

  it('normalizes countries and sends the local time as an explicit UTC instant', () => {
    const page = configured();

    page.form = form();
    page.createPromotion();

    expect(createPromotion).toHaveBeenCalledWith({
      promotion_id: 'promo-summer',
      eligible_countries: ['PL', 'DE'],
      presentations: [
        { language: 'ru', name: 'Летняя акция', description: 'Описание акции.' },
      ],
      enabled: true,
      active_from: '2026-09-01T10:00:00.000Z',
      active_until: null,
    });
  });

  it('refuses a window that ends before it starts', () => {
    const page = configured();

    page.form = form({ activeUntil: '2026-08-01T10:00' });
    page.createPromotion();

    expect(createPromotion).not.toHaveBeenCalled();
    expect(page.formError()).toContain('after');
  });

  it('refuses a repeated country', () => {
    const page = configured();

    page.form = form({ countries: 'PL, PL' });
    page.createPromotion();

    expect(createPromotion).not.toHaveBeenCalled();
    expect(page.formError()).toContain('repeated');
  });

  it('refuses a malformed language tag', () => {
    const page = configured();

    page.form = form({ language: 'russian' });
    page.createPromotion();

    expect(createPromotion).not.toHaveBeenCalled();
  });

  it('toggles the enable switch and keeps the returned revision', () => {
    const page = configured();

    page.toggleEnabled(PROMOTION);

    expect(setPromotionEnabled).toHaveBeenCalledWith('promo-welcome', false);
    expect(page.promotions()[0].enabled).toBe(false);
    expect(page.promotions()[0].revision).toBe(2);
  });

  it('does not call the API without a configured session', () => {
    const fixture = TestBed.createComponent(CatalogsPage);
    fixture.detectChanges();
    const page = fixture.componentInstance;

    page.form = form();
    page.createPromotion();
    page.toggleEnabled(PROMOTION);

    expect(listPromotions).not.toHaveBeenCalled();
    expect(createPromotion).not.toHaveBeenCalled();
    expect(setPromotionEnabled).not.toHaveBeenCalled();
  });
});
