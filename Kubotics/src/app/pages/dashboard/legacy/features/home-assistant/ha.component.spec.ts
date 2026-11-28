import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { vi } from 'vitest';
import { AzureAuthService } from '../../../../../core/services/azure-auth.service';
import { CLOUD_API_BASE, MODE_FILE } from '../../../../../core/services/dashboard-config.service';
import { HaComponent, type HaOverview } from './ha.component';

const SAMPLE_OVERVIEW: HaOverview = {
  devices: [{ entity_id: 'light.desk', name: 'Desk Lamp', state: 'on', on: true }],
  scenes: [{ entity_id: 'scene.focus', name: 'Focus', state: 'scening', on: false }],
  scripts: [],
  automations: [],
};

describe('HaComponent (Cloud & Local Bridge)', () => {
  let ctrl: HttpTestingController;
  let fakeAuth: { getIdToken: ReturnType<typeof vi.fn> };

  beforeEach(() => {
    fakeAuth = {
      getIdToken: vi.fn().mockResolvedValue('entra-test-jwt'),
    };
    TestBed.configureTestingModule({
      imports: [HaComponent],
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: AzureAuthService, useValue: fakeAuth },
      ],
    });
    ctrl = TestBed.inject(HttpTestingController);
  });

  afterEach(() => ctrl.verify());

  it('calls cloud /api/v1/ha/overview and /api/v1/ha/act with Entra Bearer token in cloud mode', async () => {
    const fixture = TestBed.createComponent(HaComponent);
    const comp = fixture.componentInstance;
    fixture.detectChanges();

    const modeReq = ctrl.expectOne(MODE_FILE);
    modeReq.flush({ mode: 'cloud', apiBase: CLOUD_API_BASE });

    await new Promise((r) => setTimeout(r, 15));

    const ovReq = ctrl.expectOne(`${CLOUD_API_BASE}/ha/overview`);
    expect(ovReq.request.method).toBe('GET');
    expect(ovReq.request.headers.get('Authorization')).toBe('Bearer entra-test-jwt');
    ovReq.flush(SAMPLE_OVERVIEW);

    expect(comp.state()?.devices.length).toBe(1);
    expect(comp.error()).toBeNull();

    comp.act(SAMPLE_OVERVIEW.devices[0], 'off');
    await new Promise((r) => setTimeout(r, 15));

    const actReq = ctrl.expectOne(`${CLOUD_API_BASE}/ha/act`);
    expect(actReq.request.method).toBe('POST');
    expect(actReq.request.headers.get('Authorization')).toBe('Bearer entra-test-jwt');
    expect(actReq.request.body).toEqual({ entity_id: 'light.desk', action: 'off' });
    actReq.flush({ ok: true });

    expect(comp.ack()).toBe('off → Desk Lamp');
    fixture.destroy();
  });

  it('preserves local /api/ha/overview route when running in h2-local mode', async () => {
    const fixture = TestBed.createComponent(HaComponent);
    const comp = fixture.componentInstance;
    fixture.detectChanges();

    const modeReq = ctrl.expectOne(MODE_FILE);
    modeReq.flush({ mode: 'h2-local', apiBase: 'http://localhost:8001/api/v1' });

    const ovReq = ctrl.expectOne((r) => r.url.endsWith('/api/ha/overview') && !r.url.includes('/api/v1/'));
    expect(ovReq.request.method).toBe('GET');
    ovReq.flush(SAMPLE_OVERVIEW);

    expect(comp.state()?.scenes[0].entity_id).toBe('scene.focus');
    expect(fakeAuth.getIdToken).not.toHaveBeenCalled();
    fixture.destroy();
  });
});
