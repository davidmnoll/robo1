/**
 * 3D Scene Renderer
 *
 * Three.js-based 3D renderer for the virtual world.
 * Renders elements and players, supports overview preview AND simultaneous
 * per-player first-person rendering onto offscreen canvases for WebRTC streaming.
 *
 * Coordinate convention (matches Editor2D and server-side VirtualWorld):
 *   2D world (x, y) -> Three.js (x, elevation, -y)
 *   yaw = 0 faces +X; +yaw rotates CCW (toward +Y in 2D / -Z in Three.js).
 */

import * as THREE from 'three';
import { WorldState, VirtualElement, VirtualPlayer } from '../WorldState';

const PREVIEW_W = 320;
const PREVIEW_H = 240;
const EYE_HEIGHT = 0.65;

export class Scene3D {
  private canvas: HTMLCanvasElement;
  private worldState: WorldState;

  private scene: THREE.Scene;
  private previewCamera: THREE.PerspectiveCamera;
  private fpCamera: THREE.PerspectiveCamera;
  private renderer: THREE.WebGLRenderer;

  // Object maps for efficient updates
  private elementMeshes: Map<number, THREE.Mesh> = new Map();
  private playerMeshes: Map<string, THREE.Group> = new Map();

  // Active player for preview window (null = overview)
  private cameraAngles = new Map<string, { pan: number; tilt: number }>();
  private activePlayer: string | null = null;

  constructor(canvas: HTMLCanvasElement, worldState: WorldState) {
    this.canvas = canvas;
    this.worldState = worldState;

    // Initialize Three.js scene
    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(0x161b2e);
    this.scene.fog = new THREE.Fog(0x161b2e, 18, 48);

    // Cameras
    this.previewCamera = new THREE.PerspectiveCamera(70, PREVIEW_W / PREVIEW_H, 0.1, 1000);
    this.previewCamera.position.set(0, 14, 14);
    this.previewCamera.lookAt(0, 0, 0);

    this.fpCamera = new THREE.PerspectiveCamera(70, PREVIEW_W / PREVIEW_H, 0.05, 100);

    // Renderer (preserveDrawingBuffer not needed because we blit immediately after render)
    this.renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
    this.renderer.setSize(PREVIEW_W, PREVIEW_H, false);
    this.renderer.setPixelRatio(1);

    // Lighting
    const ambientLight = new THREE.AmbientLight(0xdbeafe, 0.65);
    this.scene.add(ambientLight);

    const directionalLight = new THREE.DirectionalLight(0xffffff, 0.9);
    directionalLight.position.set(8, 16, 10);
    this.scene.add(directionalLight);

    const fillLight = new THREE.DirectionalLight(0x93c5fd, 0.35);
    fillLight.position.set(-10, 6, -8);
    this.scene.add(fillLight);

    // Ground plane
    const groundGeometry = new THREE.PlaneGeometry(100, 100);
    const groundMaterial = new THREE.MeshStandardMaterial({
      color: 0x263144,
      roughness: 0.85,
    });
    const ground = new THREE.Mesh(groundGeometry, groundMaterial);
    ground.rotation.x = -Math.PI / 2;
    ground.position.y = 0;
    this.scene.add(ground);

    // Grid helper
    const gridHelper = new THREE.GridHelper(100, 100, 0x475569, 0x1e293b);
    gridHelper.position.y = 0.01;
    this.scene.add(gridHelper);
  }

  resize() {
    this.canvas.width = PREVIEW_W;
    this.canvas.height = PREVIEW_H;
    this.previewCamera.aspect = PREVIEW_W / PREVIEW_H;
    this.previewCamera.updateProjectionMatrix();
    this.fpCamera.aspect = PREVIEW_W / PREVIEW_H;
    this.fpCamera.updateProjectionMatrix();
    this.renderer.setSize(PREVIEW_W, PREVIEW_H, false);
  }

  setActivePlayer(namespace: string | null) {
    this.activePlayer = namespace;
  }

  getActivePlayer(): string | null {
    return this.activePlayer;
  }

  /** Sync Three.js meshes with the latest WorldState. */
  sync() {
    this.syncElements();
    this.syncPlayers();
  }

  /**
   * Render a first-person view for `namespace` and blit it onto `targetCanvas`.
   * Uses the single shared WebGLRenderer so multiple players can stream at once
   * without hitting browser WebGL context limits.
   */
  renderPlayerView(namespace: string, targetCanvas: HTMLCanvasElement) {
    const player = this.worldState.getPlayer(namespace);
    if (!player) return;

    const ownMesh = this.playerMeshes.get(namespace);
    if (ownMesh) ownMesh.visible = false;

    const aspect = targetCanvas.width / targetCanvas.height;
    if (Math.abs(this.fpCamera.aspect - aspect) > 1e-4) {
      this.fpCamera.aspect = aspect;
      this.fpCamera.updateProjectionMatrix();
    }

    this.positionFirstPersonCamera(this.fpCamera, player);
    this.renderer.render(this.scene, this.fpCamera);

    const ctx = targetCanvas.getContext('2d');
    if (ctx) {
      ctx.drawImage(this.renderer.domElement, 0, 0, targetCanvas.width, targetCanvas.height);
    }

    if (ownMesh) ownMesh.visible = true;
  }

  /** Render the preview canvas (overview or activePlayer first-person). */
  renderPreview() {
    let hiddenMesh: THREE.Group | undefined;

    if (this.activePlayer) {
      const player = this.worldState.getPlayer(this.activePlayer);
      if (player) {
        hiddenMesh = this.playerMeshes.get(this.activePlayer);
        if (hiddenMesh) hiddenMesh.visible = false;
        this.positionFirstPersonCamera(this.previewCamera, player);
      } else {
        this.activePlayer = null;
        this.positionOverviewCamera();
      }
    } else {
      this.positionOverviewCamera();
    }

    this.renderer.render(this.scene, this.previewCamera);

    if (hiddenMesh) hiddenMesh.visible = true;
  }

  /** Convenience method: sync + render preview. */
  render() {
    this.sync();
    this.renderPreview();
  }

  private positionOverviewCamera() {
    this.previewCamera.position.set(0, 15, 15);
    this.previewCamera.lookAt(0, 0, 0);
  }

  moveCamera(namespace: string, panDelta: number, tiltDelta: number) {
    if (!Number.isFinite(panDelta) || !Number.isFinite(tiltDelta)) return;
    const current = this.cameraAngles.get(namespace) || { pan: 0, tilt: 0 };
    this.setCameraAngles(namespace, current.pan + panDelta, current.tilt + tiltDelta);
  }

  setCameraAngles(namespace: string, pan: number, tilt: number) {
    this.cameraAngles.set(namespace, { pan: THREE.MathUtils.clamp(pan, -90, 90), tilt: THREE.MathUtils.clamp(tilt, -75, 75) });
  }

  private positionFirstPersonCamera(cam: THREE.PerspectiveCamera, player: VirtualPlayer) {
    // 2D (x, y) -> Three.js (x, EYE_HEIGHT, -y)
    // Forward direction at yaw is (cos(yaw), 0, -sin(yaw))
    const px = player.x;
    const pz = -player.y;
    const angles = this.cameraAngles.get(player.namespace);
    const yaw = player.yaw + THREE.MathUtils.degToRad(angles?.pan || 0);
    const pitch = THREE.MathUtils.degToRad(angles?.tilt || 0);
    const fx = Math.cos(yaw);
    const fz = -Math.sin(yaw);
    cam.position.set(px, EYE_HEIGHT, pz);
    cam.lookAt(px + fx, EYE_HEIGHT + Math.tan(pitch), pz + fz);
  }

  private syncElements() {
    const currentIds = new Set(this.worldState.elements.map(e => e.id));

    for (const [id, mesh] of this.elementMeshes) {
      if (!currentIds.has(id)) {
        this.scene.remove(mesh);
        mesh.geometry.dispose();
        (mesh.material as THREE.Material).dispose();
        this.elementMeshes.delete(id);
      }
    }

    for (const element of this.worldState.elements) {
      let mesh = this.elementMeshes.get(element.id);

      if (!mesh) {
        mesh = this.createElementMesh(element);
        this.scene.add(mesh);
        this.elementMeshes.set(element.id, mesh);
      }

      // 2D (x, y) -> Three.js (x, elevation, -y)
      mesh.rotation.y = element.rotation || 0;

      if (element.element_type === 'wall') {
        const wallH = element.depth || 2;
        mesh.scale.set(
          Math.max(element.width || 1, 0.05),
          wallH,
          Math.max(element.height || 1, 0.05),
        );
        mesh.position.set(element.x, wallH / 2, -element.y);
      } else {
        mesh.position.set(element.x, element.z || 0.45, -element.y);
      }
    }
  }

  private createElementMesh(element: VirtualElement): THREE.Mesh {
    let geometry: THREE.BufferGeometry;
    let material: THREE.Material;

    switch (element.element_type) {
      case 'wall':
        geometry = new THREE.BoxGeometry(1, 1, 1);
        material = new THREE.MeshStandardMaterial({ color: 0x64748b, roughness: 0.7 });
        break;

      case 'fruit':
        geometry = new THREE.SphereGeometry(0.32, 16, 16);
        material = new THREE.MeshStandardMaterial({ color: 0xf59e0b, roughness: 0.4 });
        break;

      case 'note':
        geometry = new THREE.BoxGeometry(0.5, 0.5, 0.12);
        material = new THREE.MeshStandardMaterial({ color: 0x3b82f6, roughness: 0.5 });
        break;

      default:
        geometry = new THREE.BoxGeometry(0.5, 0.5, 0.5);
        material = new THREE.MeshStandardMaterial({ color: 0x888888 });
    }

    return new THREE.Mesh(geometry, material);
  }

  private syncPlayers() {
    const currentNamespaces = new Set(this.worldState.players.map(p => p.namespace));

    for (const [namespace, group] of this.playerMeshes) {
      if (!currentNamespaces.has(namespace)) {
        this.scene.remove(group);
        this.playerMeshes.delete(namespace);
      }
    }

    for (const player of this.worldState.players) {
      let group = this.playerMeshes.get(player.namespace);

      if (!group) {
        group = this.createPlayerMesh(player);
        this.scene.add(group);
        this.playerMeshes.set(player.namespace, group);
      }

      group.visible = true;
      group.position.set(player.x, 0, -player.y);
      // Rotating around +Y by +yaw maps local +X to (cos(yaw), 0, -sin(yaw))
      group.rotation.y = player.yaw;

      const bodyMesh = group.children[0] as THREE.Mesh;
      const material = bodyMesh.material as THREE.MeshStandardMaterial;
      const newColor = new THREE.Color(player.color);
      if (!material.color.equals(newColor)) {
        material.color = newColor;
      }
    }
  }

  private createPlayerMesh(player: VirtualPlayer): THREE.Group {
    const group = new THREE.Group();

    // Body (cube)
    const bodyGeometry = new THREE.BoxGeometry(0.7, 0.9, 0.7);
    const bodyMaterial = new THREE.MeshStandardMaterial({ color: player.color, roughness: 0.5 });
    const body = new THREE.Mesh(bodyGeometry, bodyMaterial);
    body.position.y = 0.45;
    group.add(body);

    // Direction indicator (cone pointing along +X)
    const indicatorGeometry = new THREE.ConeGeometry(0.16, 0.34, 8);
    const indicatorMaterial = new THREE.MeshStandardMaterial({ color: 0xf8fafc });
    const indicator = new THREE.Mesh(indicatorGeometry, indicatorMaterial);
    indicator.rotation.z = -Math.PI / 2;
    indicator.position.set(0.52, 0.55, 0);
    group.add(indicator);

    return group;
  }
}
