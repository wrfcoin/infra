import { describe, it } from 'node:test';
import * as assert from 'node:assert/strict';
import { requiredImages, WrfOrchestrator } from './wrf-orchestrator.js';

const images = { WPS_IMAGE: 'registry.example/wps:1', WRF_IMAGE: 'registry.example/wrf:1' };

describe('model images', () => {
  it('have no default', () => {
    assert.deepEqual(requiredImages(images), { wps: images.WPS_IMAGE, wrf: images.WRF_IMAGE });
    for (const name of ['WPS_IMAGE', 'WRF_IMAGE']) {
      assert.throws(() => requiredImages({ ...images, [name]: ' ' }), new RegExp(`${name} is not set`));
    }
  });

  it('are never fetched when missing', async () => {
    Object.assign(process.env, images);
    const calls: string[] = [];
    const orchestrator = Object.assign(new WrfOrchestrator({} as never), {
      docker: {
        getImage: () => ({ inspect: () => Promise.reject(new Error('no such image')) }),
        pull: () => calls.push('pull'),
        createContainer: () => calls.push('create'),
      },
    }) as unknown as { runContainer(image: string, name: string, opts: object): Promise<void> };
    await assert.rejects(
      orchestrator.runContainer(images.WRF_IMAGE, 'wrf', { binds: [], env: [], taskId: 't' }),
      /not available on this machine: no such image/,
    );
    assert.deepEqual(calls, []);
  });
});
