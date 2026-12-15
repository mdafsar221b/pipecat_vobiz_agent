import { spawn } from 'child_process';
import path from 'path';
import fs from 'fs';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

// Detect python executable from venv or system
function getPythonExecutable() {
  const winVenv = path.join(__dirname, '.venv', 'Scripts', 'python.exe');
  const posixVenv = path.join(__dirname, '.venv', 'bin', 'python');

  if (process.platform === 'win32' && fs.existsSync(winVenv)) {
    return winVenv;
  }
  if (process.platform !== 'win32' && fs.existsSync(posixVenv)) {
    return posixVenv;
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

// Detect backend port from .env or environment
function getBackendPort() {
  const envPath = path.join(__dirname, '.env');
  if (fs.existsSync(envPath)) {
    const envContent = fs.readFileSync(envPath, 'utf8');
    const portMatch = envContent.match(/^PORT\s*=\s*(\d+)/m) || envContent.match(/^HTTP_PORT\s*=\s*(\d+)/m);
    if (portMatch) return parseInt(portMatch[1], 10);
  }
  return parseInt(process.env.PORT || process.env.HTTP_PORT || '8000', 10);
}

// Detect cloudflared binary across project root and standard macOS/Linux locations
function getCloudflaredExecutable() {
  const candidates = process.platform === 'win32'
    ? [path.join(__dirname, 'cloudflared.exe')]
    : [
        path.join(__dirname, 'cloudflared'),
        '/opt/homebrew/bin/cloudflared',
        '/usr/local/bin/cloudflared',
        '/usr/bin/cloudflared',
      ];
  return candidates.find((p) => fs.existsSync(p)) || null;
}

// Read current PUBLIC_URL from .env or environment
function getConfiguredPublicUrl() {
  const envPath = path.join(__dirname, '.env');
  if (fs.existsSync(envPath)) {
    const envContent = fs.readFileSync(envPath, 'utf8');
    const match = envContent.match(/^PUBLIC_URL\s*=\s*(.*)$/m);
    if (match) return match[1].trim().replace(/^["']|["']$/g, '');
  }
  return (process.env.PUBLIC_URL || '').trim();
}

// Extract generated Quick Tunnel URL while ignoring Cloudflare API host
function extractQuickTunnelUrl(text) {
  const matches = text.match(/https:\/\/[a-z0-9-]+\.trycloudflare\.com/gi) || [];
  return matches.find((u) => !/^https:\/\/api\.trycloudflare\.com$/i.test(u)) || null;
}

// Update PUBLIC_URL in .env file with active tunnel URL
function updateEnvPublicUrl(url) {
  const envPath = path.join(__dirname, '.env');
  try {
    if (fs.existsSync(envPath)) {
      let envContent = fs.readFileSync(envPath, 'utf8');
      if (/^PUBLIC_URL\s*=/m.test(envContent)) {
        envContent = envContent.replace(/^PUBLIC_URL\s*=.*$/m, `PUBLIC_URL=${url}`);
      } else {
        envContent += `\nPUBLIC_URL=${url}\n`;
      }
      fs.writeFileSync(envPath, envContent, 'utf8');
      console.log(`  Updated PUBLIC_URL: ${url}`);
    }
  } catch (err) {
    console.warn(`  Warning: Could not auto-update .env with PUBLIC_URL (${err.message})`);
  }
}

const pythonExe = getPythonExecutable();
const backendPort = getBackendPort();
console.log('='.repeat(60));
console.log('  Starting Pipecat Vobiz Voice AI Suite');
console.log(`  Backend Python:  ${pythonExe}`);
console.log(`  Backend Server:  http://127.0.0.1:${backendPort}`);
console.log('  Frontend Vite:   http://localhost:5173');
console.log('='.repeat(60));

// Start services sequentially: tunnel first, then backend and frontend
async function main() {
  const cloudflaredExe = getCloudflaredExecutable();
  const configuredPublicUrl = getConfiguredPublicUrl();
  const hasLocalTunnelBinary = Boolean(
    cloudflaredExe && path.dirname(cloudflaredExe) === __dirname
  );
  const shouldAutoTunnel = Boolean(
    cloudflaredExe &&
      (hasLocalTunnelBinary ||
        !configuredPublicUrl ||
        /trycloudflare\.com|localhost|127\.0\.0\.1/i.test(configuredPublicUrl))
  );

  let tunnelProcess = null;
  let backend = null;
  let frontend = null;

  const shutdown = () => {
    console.log('\nShutting down servers...');
    try {
      if (process.platform === 'win32') {
        if (backend?.pid) spawn('taskkill', ['/pid', backend.pid.toString(), '/f', '/t'], { shell: true });
        if (frontend?.pid) spawn('taskkill', ['/pid', frontend.pid.toString(), '/f', '/t'], { shell: true });
        if (tunnelProcess?.pid) spawn('taskkill', ['/pid', tunnelProcess.pid.toString(), '/f', '/t'], { shell: true });
      } else {
        backend?.kill('SIGTERM');
        frontend?.kill('SIGTERM');
        tunnelProcess?.kill('SIGTERM');
      }
    } catch {
      // Process cleanup completed
    }
    process.exit(0);
  };

  process.on('SIGINT', shutdown);
  process.on('SIGTERM', shutdown);

  // 1. Initialize quick tunnel if available and not using a permanent custom domain
  if (shouldAutoTunnel) {
    console.log(`  Establishing Cloudflare tunnel (IPv4) via ${cloudflaredExe}...`);

    // Terminate any previous orphan cloudflared instances on Windows
    if (process.platform === 'win32') {
      try {
        const { execSync } = await import('child_process');
        execSync('taskkill /f /im cloudflared.exe >nul 2>&1', { stdio: 'ignore' });
      } catch {
        // No existing cloudflared process running
      }
    }

    const tunnelArgs = [
      'tunnel',
      '--edge-ip-version',
      '4',
      '--url',
      `http://127.0.0.1:${backendPort}`,
    ];
    tunnelProcess = spawn(cloudflaredExe, tunnelArgs, {
      cwd: __dirname,
      shell: false,
    });

    tunnelProcess.on('error', (err) => {
      console.warn(`  Warning: Failed to run cloudflared (${err.message})`);
    });

    // Permanent listener: updates .env whenever cloudflared emits an active tunnel URL
    const onTunnelData = (data) => {
      const url = extractQuickTunnelUrl(data.toString());
      if (url && process.env.PUBLIC_URL !== url) {
        updateEnvPublicUrl(url);
        process.env.PUBLIC_URL = url;
      }
    };
    tunnelProcess.stdout.on('data', onTunnelData);
    tunnelProcess.stderr.on('data', onTunnelData);

    // Allow up to 25s for initial tunnel connection before proceeding
    const waitForTunnel = new Promise((resolve) => {
      const cleanupListeners = () => {
        tunnelProcess.stdout.off('data', checkUrl);
        tunnelProcess.stderr.off('data', checkUrl);
        tunnelProcess.off('exit', onExit);
      };

      const timeout = setTimeout(() => {
        cleanupListeners();
        console.log('  Tunnel connection took >25s, proceeding with background sync...');
        resolve(null);
      }, 25000);

      const onExit = (code) => {
        clearTimeout(timeout);
        cleanupListeners();
        console.warn(`  Warning: cloudflared exited early (code ${code}).`);
        resolve(null);
      };

      const checkUrl = (data) => {
        const text = data.toString();
        const url = extractQuickTunnelUrl(text);
        if (url) {
          clearTimeout(timeout);
          cleanupListeners();
          resolve(url);
          return;
        }
        if (/ERR .*timeout|failed to/i.test(text)) {
          console.warn(`  [cloudflared] ${text.trim()}`);
        }
      };
      tunnelProcess.stdout.on('data', checkUrl);
      tunnelProcess.stderr.on('data', checkUrl);
      tunnelProcess.on('exit', onExit);
    });

    await waitForTunnel;
  } else if (configuredPublicUrl) {
    console.log(`  Using configured PUBLIC_URL: ${configuredPublicUrl}`);
  }

  // 2. Spawn Python backend server
  backend = spawn(pythonExe, ['backend/server.py'], {
    cwd: __dirname,
    stdio: 'inherit',
    shell: false,
    env: { ...process.env },
  });

  // 3. Spawn Vite frontend dev server
  const npmCmd = process.platform === 'win32' ? 'npm.cmd' : 'npm';
  frontend = spawn(npmCmd, ['run', 'dev'], {
    cwd: path.join(__dirname, 'frontend'),
    stdio: 'inherit',
    shell: process.platform === 'win32',
  });

  backend.on('exit', (code) => {
    if (code !== 0 && code !== null) {
      console.error(`Backend exited with code ${code}`);
      shutdown();
    }
  });

  frontend.on('exit', (code) => {
    if (code !== 0 && code !== null) {
      console.error(`Frontend exited with code ${code}`);
      shutdown();
    }
  });
}

main();
