// Browser-side camera capture (replaces the old server-side OpenCV webcam).
// Frames are captured as JPEGs and attached to a normal <form> file input, so the
// form posts them together with its CSRF token like any other upload.
(function () {
    'use strict';

    async function start(video) {
        if (!window.isSecureContext) {
            throw Object.assign(new Error('insecure'), { name: 'InsecureContextError' });
        }
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            throw Object.assign(new Error('unsupported'), { name: 'NotSupportedError' });
        }
        const stream = await navigator.mediaDevices.getUserMedia({
            video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' },
            audio: false
        });
        video.srcObject = stream;
        await video.play();
        // Wait until real frames are flowing (dimensions are 0 before that)
        for (let i = 0; i < 50 && !video.videoWidth; i++) {
            await new Promise(r => setTimeout(r, 100));
        }
        return stream;
    }

    function stop(stream, video) {
        if (stream) stream.getTracks().forEach(t => t.stop());
        if (video) video.srcObject = null;
    }

    function grab(video, canvas) {
        canvas.width = video.videoWidth;
        canvas.height = video.videoHeight;
        canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
        return new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.85));
    }

    async function captureFrames(video, count, intervalMs, onProgress) {
        const canvas = document.createElement('canvas');
        const frames = [];
        for (let i = 0; i < count; i++) {
            const blob = await grab(video, canvas);
            if (blob) frames.push(blob);
            if (onProgress) onProgress(i + 1, count);
            await new Promise(r => setTimeout(r, intervalMs));
        }
        return frames;
    }

    function attach(input, blobs) {
        const dt = new DataTransfer();
        blobs.forEach((b, i) => dt.items.add(new File([b], `frame${i + 1}.jpg`, { type: 'image/jpeg' })));
        input.files = dt.files;
    }

    function explain(err) {
        switch (err && err.name) {
            case 'NotAllowedError':
            case 'SecurityError':
                return 'Camera access was blocked. Please allow the camera for this site and try again.';
            case 'NotFoundError':
            case 'OverconstrainedError':
                return 'No camera was found. Please connect a webcam and try again.';
            case 'NotReadableError':
                return 'The camera is being used by another application. Close it and try again.';
            case 'InsecureContextError':
                return 'The camera only works over HTTPS (or on this computer via localhost). Please contact the administrator.';
            case 'NotSupportedError':
                return 'This browser does not support camera access. Please use a recent Chrome, Edge, Firefox or Safari.';
            default:
                return 'Could not start the camera. Please try again.';
        }
    }

    window.FaceCapture = { start, stop, captureFrames, attach, explain };
})();
