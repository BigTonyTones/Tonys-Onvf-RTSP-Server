#!/bin/bash

# Tonys Onvif-RTSP-AI Server - One-Line Installer
# Usage: curl -fsSL https://raw.githubusercontent.com/BigTonyTones/Tonys-Onvf-RTSP-Server/main/install.sh | sudo bash
# Or:    wget -qO- https://raw.githubusercontent.com/BigTonyTones/Tonys-Onvf-RTSP-Server/main/install.sh | sudo bash
#
# The installer asks whether to install natively (default), install with Docker,
# or update an existing Docker install. To skip the question, pass an option:
#   curl -fsSL .../install.sh | sudo bash -s -- --docker          # new Docker install
#   curl -fsSL .../install.sh | sudo bash -s -- --docker-update   # update existing Docker install
#   curl -fsSL .../install.sh | sudo bash -s -- --native          # native install (no question)
# Other options:
#   --dir <path>     Docker: folder to install into (Docker default: /opt/tonys-onvif-server)
#   --vaapi          Docker: pass the GPU (/dev/dri) to the container for GridFusion VAAPI encoding
#   --no-vaapi       Docker: do not pass the GPU through
#   -y, --yes        Docker: accept the default answer for every question

set -e

# Define colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

# Installation directory - use current directory or default if running from curl pipe
# If script is piped via curl, use a default directory, otherwise use current directory
if [ -t 0 ]; then
    # Running interactively (not piped), use current directory
    INSTALL_DIR="$(pwd)"
else
    # Piped from curl, use default directory
    INSTALL_DIR="/opt/tonys-onvif-server"
fi
INSTALLER_VERSION="2.1"
REPO_URL="https://github.com/BigTonyTones/Tonys-Onvf-RTSP-Server.git"
DOCKER_DEFAULT_DIR="/opt/tonys-onvif-server"
DOCKER_CONTAINER_NAME="onvif-rtsp-server"

# Command line options (see the header above)
INSTALL_MODE="${INSTALL_MODE:-}"   # native | docker | docker-update (empty = ask)
CUSTOM_DIR=""
VAAPI_CHOICE=""                    # yes | no (empty = ask)
ASSUME_YES=false
while [ $# -gt 0 ]; do
    case "$1" in
        --docker)                         INSTALL_MODE="docker" ;;
        --docker-update|--update-docker)  INSTALL_MODE="docker-update" ;;
        --native)                         INSTALL_MODE="native" ;;
        --dir)                            shift; CUSTOM_DIR="$1" ;;
        --dir=*)                          CUSTOM_DIR="${1#--dir=}" ;;
        --vaapi|--gpu)                    VAAPI_CHOICE="yes" ;;
        --no-vaapi|--no-gpu)              VAAPI_CHOICE="no" ;;
        -y|--yes)                         ASSUME_YES=true ;;
        -h|--help)
            echo "Usage: curl -fsSL <url>/install.sh | sudo bash -s -- [options]"
            echo "  --native          Native install (Python, MediaMTX, FFmpeg, systemd service)"
            echo "  --docker          New Docker install (docker compose up -d --build)"
            echo "  --docker-update   Update an existing Docker install (git pull, compose down, up --build)"
            echo "  --dir <path>      Docker: folder to install into (default: /opt/tonys-onvif-server)"
            echo "  --vaapi           Docker: pass the GPU (/dev/dri) through for GridFusion VAAPI"
            echo "  --no-vaapi        Docker: no GPU passthrough"
            echo "  -y, --yes         Docker: accept default answers"
            echo "With no option, the installer asks which one you want."
            exit 0 ;;
        *) echo "Unknown option: $1 (use --help)"; exit 1 ;;
    esac
    shift
done

print_banner() {
    echo ""
    echo -e "${CYAN}==============================================================${NC}"
    echo -e "${YELLOW}     Tonys Onvif-RTSP-AI Server - Automated Installer (v${INSTALLER_VERSION})${NC}"
    echo -e "${CYAN}==============================================================${NC}"
    echo ""
}

print_step() {
    echo ""
    echo -e "${BLUE}==>${NC} ${1}"
}

print_info() {
    echo -e "    ${1}"
}

print_success() {
    echo -e "    ${GREEN}[OK]${NC} ${1}"
}

print_warning() {
    echo -e "    ${YELLOW}[WARN]${NC} ${1}"
}

print_error() {
    echo -e "    ${RED}[ERROR]${NC} ${1}"
}

# Check if running as root
check_root() {
    if [ "$EUID" -ne 0 ]; then
        print_error "This installer must be run with sudo!"
        echo ""
        echo "Usage:"
        echo "  curl -fsSL https://raw.githubusercontent.com/BigTonyTones/Tonys-Onvf-RTSP-Server/main/install.sh | sudo bash"
        exit 1
    fi
}

# Detect OS
detect_os() {
    print_step "STEP 1: Detecting Operating System"
    
    # Check for macOS first
    if [[ "$OSTYPE" == "darwin"* ]]; then
        OS="macos"
        OS_VERSION=$(sw_vers -productVersion 2>/dev/null || echo "unknown")
        print_info "Operating System: macOS"
        print_info "Version: $OS_VERSION"
        print_info "Architecture: $(uname -m)"
        print_success "OS detection complete"
        return
    fi
    
    # Check for Linux distributions
    if [ -f /etc/os-release ]; then
        . /etc/os-release
        OS=$ID
        OS_VERSION=$VERSION_ID
        print_info "Operating System: $PRETTY_NAME"
        print_info "ID: $OS"
        print_info "Version: $OS_VERSION"
        print_info "Architecture: $(uname -m)"
        print_success "OS detection complete"
    else
        print_error "Cannot detect OS"
        print_info "This installer requires macOS or a modern Linux distribution"
        exit 1
    fi
}

# Install system dependencies
install_dependencies() {
    print_step "STEP 2: Installing System Dependencies"
    
    print_info "Detected OS: $OS"
    
    case $OS in
        macos)
            print_info "Using Homebrew package manager..."
            if ! command -v brew &> /dev/null; then
                print_warning "Homebrew not found. Installing Homebrew..."
                /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
            fi
            print_info "Installing: python3, git, curl, wget"
            brew install python3 git curl wget 2>/dev/null || true
            ;;
        ubuntu|debian|raspbian)
            print_info "Using apt package manager..."
            print_info "Running apt-get update..."
            apt-get update -qq
            print_info "Installing: git, python3, python3-venv, python3-pip, python-is-python3, curl, wget, libgomp1"
            apt-get install -y -qq git python3-full python3-venv python3-pip python-is-python3 curl wget libgomp1 > /dev/null 2>&1 || \
            apt-get install -y -qq git python3 python3-venv python3-pip curl wget libgomp1 > /dev/null 2>&1
            ;;
        fedora)
            print_info "Using dnf package manager..."
            print_info "Installing: git, python3, python3-pip, curl, wget"
            dnf install -y -q git python3 python3-pip curl wget > /dev/null 2>&1
            ;;
        centos|rhel|rocky|alma)
            print_info "Using yum package manager..."
            print_info "Installing: git, python3, python3-pip, curl, wget"
            yum install -y -q git python3 python3-pip curl wget > /dev/null 2>&1
            ;;
        arch|manjaro)
            print_info "Using pacman package manager..."
            print_info "Installing: git, python, python-pip, curl, wget"
            pacman -Sy --noconfirm --quiet git python python-pip curl wget > /dev/null 2>&1
            ;;
        *)
            print_warning "Unsupported OS: $OS"
            print_info "Attempting to continue with existing packages..."
            ;;
    esac
    
    print_success "System dependencies installed"
}

# Clone or update repository
clone_repository() {
    print_step "STEP 3: Setting Up Repository"
    
    print_info "Target directory: $INSTALL_DIR"
    
    cd "$INSTALL_DIR" 2>/dev/null || mkdir -p "$INSTALL_DIR"
    cd "$INSTALL_DIR"
    
    # Check if we're already in the repository (run.py exists)
    if [ -f "run.py" ]; then
        print_success "Repository already exists in this directory"
        if [ -d ".git" ]; then
            print_info "Checking for updates from GitHub..."
            git fetch --quiet origin 2>/dev/null || true
            git reset --quiet --hard origin/main 2>/dev/null || true
            print_info "Repository updated to latest version"
        fi
        return
    fi
    
    # Check if this is a git repo that needs updating
    if [ -d ".git" ]; then
        print_warning "Git repository found but incomplete"
        print_info "Pulling latest changes..."
        git fetch --quiet origin 2>/dev/null || true
        git reset --quiet --hard origin/main 2>/dev/null || true
        print_success "Repository updated"
        return
    fi
    
    # Directory exists but is not a git repo - clone to temp and copy
    print_info "Cloning repository from GitHub..."
    print_info "URL: $REPO_URL"
    TEMP_CLONE="/tmp/tonys-onvif-clone-$$"
    rm -rf "$TEMP_CLONE" 2>/dev/null || true
    
    if git clone --quiet "$REPO_URL" "$TEMP_CLONE" 2>/dev/null; then
        print_info "Clone complete, copying files..."
        cp -rf "$TEMP_CLONE"/* "$INSTALL_DIR"/ 2>/dev/null || true
        cp -rf "$TEMP_CLONE"/.git "$INSTALL_DIR"/ 2>/dev/null || true
        cp -rf "$TEMP_CLONE"/.gitignore "$INSTALL_DIR"/ 2>/dev/null || true
        print_info "Cleaning up temporary files..."
        rm -rf "$TEMP_CLONE"
        print_success "Repository ready"
    else
        print_error "Failed to clone repository"
        rm -rf "$TEMP_CLONE" 2>/dev/null || true
        exit 1
    fi
}

# Setup Python virtual environment
setup_venv() {
    print_step "STEP 4: Setting Up Python Environment"
    
    cd "$INSTALL_DIR"
    
    if [ ! -d "venv" ]; then
        print_info "Creating Python virtual environment..."
        python3 -m venv venv
        print_info "Virtual environment created: $INSTALL_DIR/venv"
    else
        print_info "Virtual environment already exists"
    fi
    
    source venv/bin/activate
    
    # Create a local tmp directory for pip to prevent "no space left on device" errors on systems with a small /tmp
    local_tmp="$INSTALL_DIR/tmp"
    mkdir -p "$local_tmp"
    chmod 777 "$local_tmp" 2>/dev/null || true
    export TMPDIR="$local_tmp"
    export TEMP="$local_tmp"
    export TMP="$local_tmp"
    print_info "Redirecting pip temporary directory to: $local_tmp"

    print_info "Upgrading pip..."
    pip install --quiet --upgrade pip 2>/dev/null
    
    print_info "Installing Python packages:"
    print_info "  - flask (web framework)"
    print_info "  - flask-cors (CORS support)"
    print_info "  - requests (HTTP client)"
    print_info "  - pyyaml (YAML parsing)"
    print_info "  - psutil (system utilities)"
    print_info "  - onvif-zeep (ONVIF protocol)"
    print_info "  - apprise (Notifications)"
    print_info "  - paramiko (SSH client for NVR listener checks)"
    print_info "  - cryptography (encrypts stored SSH passwords)"
    print_info "  - HAP-python[Camera] (Apple HomeKit support)"
    print_info "  - qrcode (QR Code generation for UI)"
    echo "Installing Python dependencies..."
    pip install --quiet flask flask-cors requests pyyaml psutil onvif-zeep apprise paramiko cryptography "HAP-python[Camera]" qrcode 2>/dev/null
    
    # Clean up local tmp directory
    rm -rf "$local_tmp"
    unset TMPDIR
    unset TEMP
    unset TMP
    
    deactivate
    
    print_success "Python environment configured"
}

# Setup AI Object Detection Engine (Optional)
setup_ai_engine() {
    print_step "STEP 4b: Setting Up AI Object Detection Engine (Optional)"
    
    cd "$INSTALL_DIR"
    
    echo -e "${YELLOW}Would you like to install the local AI Object Detection Engine (YOLO)?${NC}"
    echo -e "  This will install 'ultralytics' and 'opencv-python-headless'."
    echo -e "  If you skip this now, you can easily install it later via the Web UI."
    echo -ne "  ${CYAN}Install AI Engine now? (y/N):${NC} "
    
    # Read from /dev/tty to support piped execution (e.g. curl | bash)
    if [ -c /dev/tty ]; then
        read -r install_ai < /dev/tty
    else
        read -r install_ai
    fi
    
    if [[ $install_ai == [yY] || $install_ai == [yY][eE][sS] ]]; then
        echo ""
        echo -e "  ${CYAN}Which PyTorch backend would you like to install?${NC}"
        echo ""
        echo -e "    ${GREEN}1)${NC} CPU Only           (~200MB download, works everywhere)"
        echo -e "    ${GREEN}2)${NC} NVIDIA CUDA GPU    (~2.5GB download, requires NVIDIA GPU + drivers)"
        echo -e "    ${GREEN}3)${NC} Auto-detect         (Recommended for Apple Silicon / macOS)"
        echo ""
        echo -ne "  ${CYAN}Select an option [1/2/3] (default: 1):${NC} "
        
        if [ -c /dev/tty ]; then
            read -r ai_backend < /dev/tty
        else
            read -r ai_backend
        fi
        
        print_info "Activating Python virtual environment..."
        source venv/bin/activate
        
        # Create a local tmp directory for pip to prevent "no space left on device" errors on systems with a small /tmp
        local_tmp="$INSTALL_DIR/tmp"
        mkdir -p "$local_tmp"
        chmod 777 "$local_tmp" 2>/dev/null || true
        export TMPDIR="$local_tmp"
        export TEMP="$local_tmp"
        export TMP="$local_tmp"
        print_info "Redirecting pip temporary directory to: $local_tmp"
        
        case $ai_backend in
            2)
                print_info "Installing PyTorch with NVIDIA CUDA support (~2.5GB download)..."
                print_info "This may take several minutes depending on your internet speed."
                # Detect best CUDA version available
                if command -v nvidia-smi &> /dev/null; then
                    CUDA_VER=$(nvidia-smi 2>/dev/null | grep -oP 'CUDA Version: \K[0-9]+\.[0-9]+' || echo "")
                    CUDA_MAJOR=$(echo "$CUDA_VER" | cut -d. -f1)
                    if [ "$CUDA_MAJOR" -ge 13 ] 2>/dev/null; then
                        TORCH_INDEX="https://download.pytorch.org/whl/cu130"
                        print_info "Detected CUDA $CUDA_VER — using cu130 wheels"
                    elif [ "$CUDA_MAJOR" -ge 12 ] 2>/dev/null; then
                        TORCH_INDEX="https://download.pytorch.org/whl/cu121"
                        print_info "Detected CUDA $CUDA_VER — using cu121 wheels"
                    else
                        TORCH_INDEX="https://download.pytorch.org/whl/cu121"
                        print_info "Detected CUDA $CUDA_VER — defaulting to cu121 wheels"
                    fi
                else
                    TORCH_INDEX="https://download.pytorch.org/whl/cu121"
                    print_warning "nvidia-smi not found. Defaulting to CUDA 12.1 wheels."
                    print_info "Make sure NVIDIA drivers are installed for GPU acceleration."
                fi
                pip install --no-cache-dir torch torchvision torchaudio --index-url "$TORCH_INDEX"
                ;;
            3)
                print_info "Installing PyTorch with auto-detection (default pip)..."
                print_info "On Apple Silicon this will use Metal Performance Shaders (MPS)."
                pip install --no-cache-dir torch torchvision torchaudio
                ;;
            *)
                print_info "Installing PyTorch CPU-only (~200MB download)..."
                pip install --no-cache-dir torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cpu
                ;;
        esac
        
        print_info "Installing 'ultralytics' (YOLO framework)..."
        pip install --no-cache-dir ultralytics
        
        print_info "Installing 'easyocr' (License Plate character recognition)..."
        pip install --no-cache-dir easyocr
        
        print_info "Uninstalling standard opencv-python if present to prevent GL conflicts..."
        pip uninstall -y opencv-python 2>/dev/null || true
        
        print_info "Installing 'opencv-python-headless' (force-reinstall to keep cv2 intact)..."
        pip install --no-cache-dir --force-reinstall --no-deps opencv-python-headless
        
        print_info "Verifying AI imports (cv2, ultralytics)..."
        if python -c "import cv2, ultralytics; print(f'Verified: OpenCV {cv2.__version__}, Ultralytics {ultralytics.__version__}')"; then
            print_success "AI imports verified"
        else
            print_warning "AI import verification failed — check errors above"
        fi
        
        # Clean up local tmp directory
        rm -rf "$local_tmp"
        unset TMPDIR
        unset TEMP
        unset TMP
        
        deactivate
        print_success "AI Object Detection Engine installed successfully"
    else
        print_info "Skipped AI Engine installation. You can install it later via the Web UI."
    fi
}

# Detect system architecture
detect_arch() {
    ARCH=$(uname -m)
    case $ARCH in
        x86_64|amd64)
            ARCH="amd64"
            ;;
        aarch64|arm64)
            ARCH="arm64"
            ;;
        armv7l|armhf)
            ARCH="armv7"
            ;;
        armv6l)
            ARCH="armv6"
            ;;
        *)
            print_warning "Unknown architecture: $ARCH. Defaulting to amd64."
            ARCH="amd64"
            ;;
    esac
}

# Install MediaMTX
install_mediamtx() {
    print_step "STEP 5: Installing MediaMTX (RTSP Server)"
    
    cd "$INSTALL_DIR"
    
    # Skip if already exists and is executable
    if [ -f "mediamtx" ] && [ -x "mediamtx" ]; then
        print_success "MediaMTX already installed"
        print_info "Location: $INSTALL_DIR/mediamtx"
        return
    fi
    
    detect_arch
    
    # Determine OS type for download
    if [ "$OS" == "macos" ]; then
        MEDIAMTX_OS="darwin"
    else
        MEDIAMTX_OS="linux"
    fi
    
    # MediaMTX version and download URL
    MEDIAMTX_VERSION="1.23.0"
    MEDIAMTX_URL="https://github.com/bluenviron/mediamtx/releases/download/v${MEDIAMTX_VERSION}/mediamtx_v${MEDIAMTX_VERSION}_${MEDIAMTX_OS}_${ARCH}.tar.gz"
    
    print_info "Downloading MediaMTX v${MEDIAMTX_VERSION}..."
    print_info "Platform: ${MEDIAMTX_OS}/${ARCH}"
    print_info "URL: $MEDIAMTX_URL"
    
    # Download and extract
    curl -fsSL "$MEDIAMTX_URL" -o /tmp/mediamtx.tar.gz 2>/dev/null || {
        print_warning "Failed to download MediaMTX"
        print_info "You can install it manually later"
        return
    }
    
    print_info "Extracting MediaMTX..."
    tar -xzf /tmp/mediamtx.tar.gz -C "$INSTALL_DIR" mediamtx 2>/dev/null || {
        tar -xzf /tmp/mediamtx.tar.gz -C "$INSTALL_DIR" 2>/dev/null
    }
    
    print_info "Cleaning up..."
    rm -f /tmp/mediamtx.tar.gz
    chmod +x "$INSTALL_DIR/mediamtx" 2>/dev/null || true
    
    print_success "MediaMTX v${MEDIAMTX_VERSION} installed"
}

# Install FFmpeg
install_ffmpeg() {
    print_step "STEP 6: Installing FFmpeg (Video Processing)"
    
    cd "$INSTALL_DIR"
    
    # Check if FFmpeg is already in the system PATH
    if command -v ffmpeg &> /dev/null; then
        FFMPEG_VERSION=$(ffmpeg -version 2>&1 | head -n1)
        print_success "FFmpeg already available in PATH"
        print_info "$FFMPEG_VERSION"
        return
    fi
    
    # Check if local ffmpeg exists in ffmpeg subdirectory
    if [ -f "ffmpeg/ffmpeg" ] && [ -x "ffmpeg/ffmpeg" ]; then
        print_success "FFmpeg already installed locally"
        print_info "Location: $INSTALL_DIR/ffmpeg/ffmpeg"
        return
    fi
    
    detect_arch
    
    if [ "$OS" == "macos" ]; then
        # Install via Homebrew on macOS
        print_info "Installing FFmpeg via Homebrew..."
        if ! command -v brew &> /dev/null; then
            print_warning "Homebrew not found. Installing Homebrew first..."
            /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
        fi
        
        brew install ffmpeg 2>/dev/null || {
            print_error "Failed to install FFmpeg via Homebrew"
            print_info "Please install manually: brew install ffmpeg"
            exit 1
        }
        print_success "FFmpeg installed via Homebrew"
    else
        # Linux: Try package manager first, then fallback to static build
        FFMPEG_INSTALLED=false
        
        print_info "Attempting to install FFmpeg via package manager..."
        case $OS in
            ubuntu|debian|raspbian)
                print_info "Running: apt-get install -y ffmpeg"
                if apt-get install -y -qq ffmpeg > /dev/null 2>&1; then
                    print_success "FFmpeg installed via apt"
                    FFMPEG_INSTALLED=true
                fi
                ;;
            fedora)
                print_info "Running: dnf install -y ffmpeg"
                if dnf install -y -q ffmpeg > /dev/null 2>&1; then
                    print_success "FFmpeg installed via dnf"
                    FFMPEG_INSTALLED=true
                fi
                ;;
            centos|rhel|rocky|alma)
                print_info "Running: yum install -y ffmpeg"
                if yum install -y -q ffmpeg > /dev/null 2>&1; then
                    print_success "FFmpeg installed via yum"
                    FFMPEG_INSTALLED=true
                fi
                ;;
            arch|manjaro)
                print_info "Running: pacman -S --noconfirm ffmpeg"
                if pacman -Sy --noconfirm --quiet ffmpeg > /dev/null 2>&1; then
                    print_success "FFmpeg installed via pacman"
                    FFMPEG_INSTALLED=true
                fi
                ;;
        esac
        
        # If package manager install succeeded, verify and return
        if [ "$FFMPEG_INSTALLED" = true ]; then
            if command -v ffmpeg &> /dev/null; then
                FFMPEG_VERSION=$(ffmpeg -version 2>&1 | head -n1)
                print_info "Verified: $FFMPEG_VERSION"
                return
            fi
        fi
        
        # Fallback: Download static build
        print_warning "Package manager install failed or FFmpeg not available in repos"
        print_info "Downloading static FFmpeg build as fallback..."
        
        # Create ffmpeg subdirectory
        mkdir -p "$INSTALL_DIR/ffmpeg"
        
        # Determine download URL based on architecture
        if [ "$ARCH" == "amd64" ]; then
            FFMPEG_URL="https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz"
        elif [ "$ARCH" == "arm64" ]; then
            FFMPEG_URL="https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz"
        elif [ "$ARCH" == "armv7" ] || [ "$ARCH" == "armv6" ]; then
            FFMPEG_URL="https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-armhf-static.tar.xz"
        else
            print_error "No static FFmpeg build available for architecture: $ARCH"
            print_info "Please install FFmpeg manually for your system"
            exit 1
        fi
        
        print_info "Architecture: $ARCH"
        print_info "Download URL: $FFMPEG_URL"
        
        # Download FFmpeg
        if ! curl -fsSL "$FFMPEG_URL" -o /tmp/ffmpeg.tar.xz 2>/dev/null; then
            print_error "Failed to download FFmpeg from $FFMPEG_URL"
            print_info "Please check your internet connection and try again"
            exit 1
        fi
        
        print_info "Download complete. Extracting FFmpeg..."
        
        # Extract FFmpeg
        mkdir -p /tmp/ffmpeg-extract
        if ! tar -xJf /tmp/ffmpeg.tar.xz -C /tmp/ffmpeg-extract 2>/dev/null; then
            print_error "Failed to extract FFmpeg archive"
            rm -rf /tmp/ffmpeg.tar.xz /tmp/ffmpeg-extract
            exit 1
        fi
        
        # Copy binaries
        print_info "Installing FFmpeg binaries to $INSTALL_DIR/ffmpeg/..."
        if ! find /tmp/ffmpeg-extract -name "ffmpeg" -type f -exec cp {} "$INSTALL_DIR/ffmpeg/ffmpeg" \;; then
            print_error "Failed to copy ffmpeg binary"
            rm -rf /tmp/ffmpeg.tar.xz /tmp/ffmpeg-extract
            exit 1
        fi
        
        if ! find /tmp/ffmpeg-extract -name "ffprobe" -type f -exec cp {} "$INSTALL_DIR/ffmpeg/ffprobe" \;; then
            print_warning "Failed to copy ffprobe binary (non-critical)"
        fi
        
        # Set permissions
        chmod +x "$INSTALL_DIR/ffmpeg/ffmpeg" 2>/dev/null || true
        chmod +x "$INSTALL_DIR/ffmpeg/ffprobe" 2>/dev/null || true
        
        # Cleanup
        print_info "Cleaning up temporary files..."
        rm -rf /tmp/ffmpeg.tar.xz /tmp/ffmpeg-extract
        
        # Verify installation
        if [ -x "$INSTALL_DIR/ffmpeg/ffmpeg" ]; then
            FFMPEG_VERSION=$("$INSTALL_DIR/ffmpeg/ffmpeg" -version 2>&1 | head -n1)
            print_success "FFmpeg installed successfully to $INSTALL_DIR/ffmpeg/"
            print_info "$FFMPEG_VERSION"
        else
            print_error "FFmpeg installation verification failed"
            exit 1
        fi
    fi
}

# Set permissions
set_permissions() {
    print_step "Setting permissions..."
    
    cd "$INSTALL_DIR"
    
    chmod +x start_ubuntu_25.sh 2>/dev/null || true
    
    if [ -f "mediamtx" ]; then
        chmod +x mediamtx
    fi
    
    if [ -f "ffmpeg" ]; then
        chmod +x ffmpeg
    fi
    
    print_success "Permissions configured"
}

# Create system service (systemd for Linux, launchd for macOS)
create_system_service() {
    if [ "$OS" == "macos" ]; then
        print_step "Creating launchd service..."
        
        cat > /Library/LaunchDaemons/com.tonys.onvif-server.plist << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.tonys.onvif-server</string>
    <key>ProgramArguments</key>
    <array>
        <string>$INSTALL_DIR/venv/bin/python</string>
        <string>$INSTALL_DIR/run.py</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$INSTALL_DIR</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin</string>
    </dict>
    <key>StandardOutPath</key>
    <string>$INSTALL_DIR/logs/stdout.log</string>
    <key>StandardErrorPath</key>
    <string>$INSTALL_DIR/logs/stderr.log</string>
</dict>
</plist>
EOF
        mkdir -p "$INSTALL_DIR/logs" 2>/dev/null || true

        # LaunchDaemons require the plist to be owned by root:wheel and not be
        # group/world-writable, otherwise launchd refuses to load it.
        chown root:wheel /Library/LaunchDaemons/com.tonys.onvif-server.plist 2>/dev/null || true
        chmod 644 /Library/LaunchDaemons/com.tonys.onvif-server.plist 2>/dev/null || true

        print_success "Launchd service created (com.tonys.onvif-server)"
    else
        print_step "Creating systemd service..."
        
        cat > /etc/systemd/system/tonys-onvif.service << 'EOF'
[Unit]
Description=Tonys Onvif-RTSP-AI Server
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/tonys-onvif-server
ExecStart=/opt/tonys-onvif-server/venv/bin/python /opt/tonys-onvif-server/run.py
Restart=on-failure
RestartSec=5
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
EOF

        systemctl daemon-reload 2>/dev/null || true
        print_success "Systemd service created (tonys-onvif.service)"
    fi
}

# Create convenience commands
create_commands() {
    print_step "Creating convenience commands..."
    
    # Ensure /usr/local/bin directory exists (common issue on modern macOS)
    mkdir -p /usr/local/bin
    
    # Create a 'tonys-onvif' command
    cat > /usr/local/bin/tonys-onvif << 'EOF'
#!/bin/bash
cd /opt/tonys-onvif-server
sudo ./start_ubuntu_25.sh
EOF
    chmod +x /usr/local/bin/tonys-onvif
    
    print_success "Command 'tonys-onvif' created"
}

# Print completion message
print_completion() {
    echo ""
    echo -e "${GREEN}╔══════════════════════════════════════════════════════════════╗${NC}"
    echo -e "${GREEN}║${NC}          ${GREEN}Installation Complete!${NC}                              ${GREEN}║${NC}"
    echo -e "${GREEN}╚══════════════════════════════════════════════════════════════╝${NC}"
    echo ""
    echo -e "  ${CYAN}Installation Path:${NC} $INSTALL_DIR"
    echo ""
    echo -e "  ${YELLOW}To start the server:${NC}"
    echo "    sudo tonys-onvif"
    echo ""
    echo -e "  ${YELLOW}Or manually:${NC}"
    echo "    cd $INSTALL_DIR && sudo ./start_ubuntu_25.sh"
    echo ""
    
    if [ "$OS" == "macos" ]; then
        echo -e "  ${YELLOW}To enable auto-start on boot (and run it now):${NC}"
        echo "    sudo launchctl bootstrap system /Library/LaunchDaemons/com.tonys.onvif-server.plist"
        echo ""
        echo -e "  ${YELLOW}To stop the service:${NC}"
        echo "    sudo launchctl bootout system /Library/LaunchDaemons/com.tonys.onvif-server.plist"
    else
        echo -e "  ${YELLOW}To enable auto-start on boot:${NC}"
        echo "    sudo systemctl enable tonys-onvif"
        echo "    sudo systemctl start tonys-onvif"
    fi
    
    echo ""
    echo -e "  ${YELLOW}Web UI:${NC} http://localhost:5552"
    echo ""
    echo -e "  ${CYAN}Thank you for using Tonys Onvif-RTSP-AI Server!${NC}"
    echo ""
}

# ==============================================================
#  Docker install / update
# ==============================================================

# Ask a question on the terminal, even when the script is piped (curl | bash).
# Usage: ask "Question" default_answer  -> sets ANSWER
ask() {
    local question="$1" default="$2"
    ANSWER=""
    if [ "$ASSUME_YES" = true ]; then
        ANSWER="$default"
        echo -e "  ${CYAN}${question}${NC} $default"
        return 0
    fi
    echo -ne "  ${CYAN}${question}${NC} "
    read -r ANSWER 2>/dev/null < /dev/tty || ANSWER=""
    [ -z "$ANSWER" ] && ANSWER="$default"
    return 0
}

is_yes() {
    [[ "$1" == [yY] || "$1" == [yY][eE][sS] ]]
}

# Folder of an existing Docker install (from the running/stopped container), if any
find_existing_docker_dir() {
    EXISTING_DOCKER_DIR=""
    command -v docker &> /dev/null || return 0
    if docker ps -a --format '{{.Names}}' 2>/dev/null | grep -qx "$DOCKER_CONTAINER_NAME"; then
        EXISTING_DOCKER_DIR=$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "$DOCKER_CONTAINER_NAME" 2>/dev/null || true)
        [ "$EXISTING_DOCKER_DIR" = "<no value>" ] && EXISTING_DOCKER_DIR=""
    fi
    return 0
}

# Ask how to install, unless an option already chose it
choose_install_mode() {
    [ -n "$INSTALL_MODE" ] && return

    find_existing_docker_dir
    local default="1"
    echo ""
    echo -e "${YELLOW}How would you like to install Tonys Onvif-RTSP-AI Server?${NC}"
    echo ""
    echo -e "    ${GREEN}1)${NC} Native install       (Python + MediaMTX + FFmpeg on this machine, systemd service)"
    echo -e "    ${GREEN}2)${NC} Docker install       (runs in a container with docker compose)"
    echo -e "    ${GREEN}3)${NC} Update my existing Docker install"
    if [ -n "$EXISTING_DOCKER_DIR" ]; then
        default="3"
        echo ""
        print_info "Found an existing Docker install in: $EXISTING_DOCKER_DIR"
    fi
    echo ""
    ask "Select an option [1/2/3] (default: $default):" "$default"
    case "$ANSWER" in
        2) INSTALL_MODE="docker" ;;
        3) INSTALL_MODE="docker-update" ;;
        *) INSTALL_MODE="native" ;;
    esac
}

# Work out which folder the Docker install lives in
resolve_docker_dir() {
    if [ -n "$CUSTOM_DIR" ]; then
        INSTALL_DIR="$CUSTOM_DIR"
        return 0
    fi
    find_existing_docker_dir
    if [ -n "$EXISTING_DOCKER_DIR" ] && [ -f "$EXISTING_DOCKER_DIR/docker-compose.yml" ]; then
        INSTALL_DIR="$EXISTING_DOCKER_DIR"
    elif [ -f "$(pwd)/docker-compose.yml" ] && [ -f "$(pwd)/run.py" ]; then
        INSTALL_DIR="$(pwd)"
    else
        INSTALL_DIR="$DOCKER_DEFAULT_DIR"
    fi
}

# git and curl are all the Docker path needs on the host
install_docker_prereqs() {
    print_step "Installing git and curl"
    case $OS in
        ubuntu|debian|raspbian)
            apt-get update -qq
            apt-get install -y -qq git curl ca-certificates > /dev/null 2>&1 ;;
        fedora)
            dnf install -y -q git curl > /dev/null 2>&1 ;;
        centos|rhel|rocky|alma)
            yum install -y -q git curl > /dev/null 2>&1 ;;
        arch|manjaro)
            pacman -Sy --noconfirm --quiet git curl > /dev/null 2>&1 ;;
        macos)
            command -v git &> /dev/null || print_warning "git not found. Install it with: xcode-select --install" ;;
    esac
    if ! command -v git &> /dev/null; then
        print_error "git is required but could not be installed"
        exit 1
    fi
    print_success "git and curl ready"
}

# Install Docker Engine and the compose plugin if they are missing
install_docker() {
    print_step "Checking Docker"

    if [ "$OS" == "macos" ]; then
        if ! command -v docker &> /dev/null; then
            print_error "Docker is not installed."
            print_info "Install Docker Desktop for Mac first: https://www.docker.com/products/docker-desktop/"
            print_info "Then run this installer again."
            exit 1
        fi
        print_warning "On macOS, Docker Desktop must have host networking enabled"
        print_info "(Settings > Resources > Network > Enable host networking)."
    elif ! command -v docker &> /dev/null; then
        print_info "Docker not found. Installing Docker Engine..."
        case $OS in
            arch|manjaro)
                pacman -Sy --noconfirm --quiet docker docker-compose > /dev/null 2>&1 ;;
            *)
                # Docker's official convenience script (Ubuntu, Debian, Raspberry Pi OS, Fedora, CentOS, RHEL...)
                curl -fsSL https://get.docker.com -o /tmp/get-docker.sh
                sh /tmp/get-docker.sh
                rm -f /tmp/get-docker.sh ;;
        esac
        if ! command -v docker &> /dev/null; then
            print_error "Docker installation failed."
            print_info "Install Docker manually (https://docs.docker.com/engine/install/) and run this installer again."
            exit 1
        fi
        print_success "Docker installed"
    else
        print_success "Docker already installed ($(docker --version 2>/dev/null))"
    fi

    # Make sure the Docker service is running and starts on boot
    if [ "$OS" != "macos" ] && command -v systemctl &> /dev/null; then
        systemctl enable --now docker > /dev/null 2>&1 || true
    fi
    if ! docker info > /dev/null 2>&1; then
        print_error "Docker is installed but not running. Start it and run this installer again."
        exit 1
    fi

    # Compose plugin ("docker compose")
    if docker compose version > /dev/null 2>&1; then
        print_success "Docker Compose ready ($(docker compose version --short 2>/dev/null || echo 'plugin'))"
        return 0
    fi
    print_info "Docker Compose plugin not found. Installing..."
    case $OS in
        ubuntu|debian|raspbian)
            apt-get install -y -qq docker-compose-plugin > /dev/null 2>&1 || \
            apt-get install -y -qq docker-compose-v2 > /dev/null 2>&1 || true ;;
        fedora)
            dnf install -y -q docker-compose-plugin > /dev/null 2>&1 || true ;;
        centos|rhel|rocky|alma)
            yum install -y -q docker-compose-plugin > /dev/null 2>&1 || true ;;
        arch|manjaro)
            pacman -Sy --noconfirm --quiet docker-compose > /dev/null 2>&1 || true ;;
    esac
    if ! docker compose version > /dev/null 2>&1; then
        # Fallback: download the plugin binary straight from GitHub
        local carch
        case "$(uname -m)" in
            x86_64|amd64)  carch="x86_64" ;;
            aarch64|arm64) carch="aarch64" ;;
            armv7l|armhf)  carch="armv7" ;;
            armv6l)        carch="armv6" ;;
            *)             carch="$(uname -m)" ;;
        esac
        mkdir -p /usr/local/lib/docker/cli-plugins
        curl -fsSL "https://github.com/docker/compose/releases/latest/download/docker-compose-linux-${carch}" \
            -o /usr/local/lib/docker/cli-plugins/docker-compose 2>/dev/null && \
            chmod +x /usr/local/lib/docker/cli-plugins/docker-compose || true
    fi
    if docker compose version > /dev/null 2>&1; then
        print_success "Docker Compose installed"
    else
        print_error "Could not install the Docker Compose plugin."
        print_info "See https://docs.docker.com/compose/install/linux/ and run this installer again."
        exit 1
    fi
}

# Clone the repo (new install) or pull the latest code (update)
docker_get_code() {
    print_step "Getting the latest code"
    print_info "Folder: $INSTALL_DIR"

    if [ -d "$INSTALL_DIR/.git" ]; then
        cd "$INSTALL_DIR"
        print_info "Running: git pull"
        if ! git pull; then
            print_warning "git pull failed (local changes?). Continuing with the code already in this folder."
        fi
    elif [ -f "$INSTALL_DIR/docker-compose.yml" ]; then
        print_warning "Folder is not a git clone, so it can't be updated with git pull. Using it as-is."
    elif [ ! -d "$INSTALL_DIR" ] || [ -z "$(ls -A "$INSTALL_DIR" 2>/dev/null)" ]; then
        print_info "Running: git clone $REPO_URL"
        mkdir -p "$(dirname "$INSTALL_DIR")"
        git clone "$REPO_URL" "$INSTALL_DIR"
    else
        print_error "$INSTALL_DIR already exists and is not a copy of the server."
        print_info "Pick another folder with: --dir /path/to/folder"
        exit 1
    fi
    cd "$INSTALL_DIR"
    mkdir -p data
    print_success "Code ready"
}

# The native install uses the same port (host networking), so it can't run alongside Docker
stop_native_service() {
    command -v systemctl &> /dev/null || return 0
    if systemctl is-active --quiet tonys-onvif 2>/dev/null || systemctl is-enabled --quiet tonys-onvif 2>/dev/null; then
        print_step "Native install detected"
        print_warning "The native 'tonys-onvif' service would clash with the container (same ports)."
        ask "Stop and disable the native service? (Y/n):" "y"
        if is_yes "$ANSWER"; then
            systemctl stop tonys-onvif 2>/dev/null || true
            systemctl disable tonys-onvif > /dev/null 2>&1 || true
            print_success "Native service stopped and disabled (re-enable with: sudo systemctl enable --now tonys-onvif)"
        else
            print_warning "Leaving the native service alone. The container may fail to bind its ports."
        fi
    fi
    return 0
}

# Optional GPU passthrough for GridFusion VAAPI encoding. Written to
# docker-compose.override.yml so docker-compose.yml stays untouched and git pull keeps working.
setup_docker_gpu() {
    local override="$INSTALL_DIR/docker-compose.override.yml"
    local marker="# Created by install.sh"

    # Leave an override file the user wrote themselves alone
    if [ -f "$override" ] && ! grep -q "$marker" "$override"; then
        print_info "Keeping your own docker-compose.override.yml"
        return 0
    fi
    if [ ! -e /dev/dri ]; then
        [ "$VAAPI_CHOICE" = "yes" ] && print_warning "--vaapi was given but /dev/dri does not exist on this machine. Skipping."
        return 0
    fi

    local enable="$VAAPI_CHOICE"
    if [ -z "$enable" ]; then
        if [ -f "$override" ]; then
            enable="yes"   # keep what the user chose last time
        else
            print_step "GPU acceleration (optional)"
            print_info "An Intel/AMD GPU was found (/dev/dri)."
            print_info "Passing it to the container lets GridFusion use VAAPI hardware encoding."
            ask "Enable GPU passthrough? (Y/n):" "y"
            is_yes "$ANSWER" && enable="yes" || enable="no"
        fi
    fi

    if [ "$enable" = "yes" ]; then
        cat > "$override" << EOF
$marker (GPU passthrough for GridFusion VAAPI encoding).
# Delete this file to turn GPU passthrough off.
services:
  onvif-rtsp-server:
    devices:
      - /dev/dri:/dev/dri
EOF
        print_success "GPU passthrough on. Pick \"VAAPI\" under Settings > Engine after startup."
    elif [ -f "$override" ]; then
        rm -f "$override"
        print_info "GPU passthrough off"
    fi
}

docker_start() {
    cd "$INSTALL_DIR"
    if [ "$INSTALL_MODE" = "docker-update" ]; then
        print_step "Rebuilding and restarting the container"
        print_info "Running: docker compose down && docker compose up -d --build"
        docker compose down
    else
        print_step "Building and starting the container"
        print_info "Running: docker compose up -d --build (the first build can take several minutes)"
    fi
    docker compose up -d --build
    print_success "Container is running"
}

print_docker_completion() {
    local title="Docker Installation Complete!"
    [ "$INSTALL_MODE" = "docker-update" ] && title="Docker Update Complete!     "
    echo ""
    echo -e "${GREEN}╔══════════════════════════════════════════════════════════════╗${NC}"
    echo -e "${GREEN}║${NC}          ${GREEN}${title}${NC}                       ${GREEN}║${NC}"
    echo -e "${GREEN}╚══════════════════════════════════════════════════════════════╝${NC}"
    echo ""
    echo -e "  ${CYAN}Installation Path:${NC} $INSTALL_DIR"
    echo -e "  ${CYAN}Settings & data:${NC}   $INSTALL_DIR/data"
    echo ""
    echo -e "  ${YELLOW}Web UI:${NC} http://localhost:5552"
    echo ""
    echo -e "  ${YELLOW}Useful commands${NC} (run inside $INSTALL_DIR):"
    echo "    sudo docker compose logs -f      # view logs"
    echo "    sudo docker compose restart      # restart"
    echo "    sudo docker compose down         # stop"
    echo ""
    echo -e "  ${YELLOW}To update later:${NC}"
    echo "    curl -fsSL https://raw.githubusercontent.com/BigTonyTones/Tonys-Onvf-RTSP-Server/main/install.sh | sudo bash -s -- --docker-update"
    echo -e "  ${YELLOW}or:${NC}"
    echo "    cd $INSTALL_DIR && sudo git pull && sudo docker compose down && sudo docker compose up -d --build"
    echo ""
    echo -e "  The container restarts automatically on boot (restart: unless-stopped)."
    echo ""
    echo -e "  ${CYAN}Thank you for using Tonys Onvif-RTSP-AI Server!${NC}"
    echo ""
}

docker_main() {
    resolve_docker_dir
    if [ "$INSTALL_MODE" = "docker-update" ]; then
        print_step "Updating Docker install"
        if [ ! -f "$INSTALL_DIR/docker-compose.yml" ]; then
            print_error "No Docker install found in $INSTALL_DIR"
            print_info "Point to it with: --dir /path/to/Tonys-Onvf-RTSP-Server"
            print_info "Or choose a new Docker install (option 2 / --docker)."
            exit 1
        fi
    else
        print_step "Docker install"
    fi
    print_info "Folder: $INSTALL_DIR"

    install_docker_prereqs
    install_docker
    docker_get_code
    stop_native_service
    setup_docker_gpu
    docker_start
    print_docker_completion
}

# Main installation flow
main() {
    print_banner
    check_root
    detect_os
    choose_install_mode
    if [ "$INSTALL_MODE" = "docker" ] || [ "$INSTALL_MODE" = "docker-update" ]; then
        docker_main
        return
    fi
    install_dependencies
    clone_repository
    setup_venv
    # setup_ai_engine
    install_mediamtx
    install_ffmpeg
    set_permissions
    create_system_service
    create_commands
    print_completion
    
    # Ask if user wants to start the server now
    echo ""
    echo -e "${YELLOW}Would you like to start the server now? (y/n):${NC} "
    
    if [ -c /dev/tty ]; then
        read -r start_now < /dev/tty
    else
        read -r start_now
    fi
    
    if [[ $start_now == [yY] || $start_now == [yY][eE][sS] ]]; then
        echo ""
        echo -e "${GREEN}Starting Tonys Onvif-RTSP-AI Server...${NC}"
        echo ""
        cd "$INSTALL_DIR"

        if [ "$OS" == "macos" ]; then
            # On macOS, start via launchd so the server runs detached from this
            # terminal session (survives quitting Terminal) and restarts on boot.
            # Clear any stale registration first, then bootstrap into the system domain.
            launchctl bootout system /Library/LaunchDaemons/com.tonys.onvif-server.plist 2>/dev/null || true
            if launchctl bootstrap system /Library/LaunchDaemons/com.tonys.onvif-server.plist 2>/dev/null; then
                launchctl enable system/com.tonys.onvif-server 2>/dev/null || true
                print_success "Server started via launchd and enabled on boot."
                echo -e "  ${CYAN}Web UI:${NC} http://localhost:5552"
            else
                print_error "Failed to start the launchd service."
                echo -e "  ${YELLOW}Try manually:${NC} sudo launchctl bootstrap system /Library/LaunchDaemons/com.tonys.onvif-server.plist"
            fi
        else
            exec ./start_ubuntu_25.sh
        fi
    else
        echo ""
        echo -e "${CYAN}Server not started. You can start it later with:${NC}"
        echo "  sudo tonys-onvif"
        echo ""
    fi
}

# Run main function
main

