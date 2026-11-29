        // ==========================================
        // Tab 2 (Artwork) Dynamic Live Poster Preview
        // ==========================================
        let artworkPreviewState = 'airing'; // 'airing' | 'normal'
        let artworkPreviewShape = 'portrait'; // 'portrait' | 'landscape'
        let userWatchlistSamplePool = [];
        let recentAnimeSampleIndices = [];
        let sampleAnimeIndex = 0;

        const CURATED_POSTER_SAMPLES = [
            {
                title: "JUJUTSU KAISEN",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx113415-LHBAeoZDIsnF.jpg",
                banner: "https://images.metahub.space/background/medium/tt12343534/img",
                score: "8.6",
                imdb_id: "tt12343534",
                mal_id: "40748",
                anilist_id: "113415",
                kitsu_id: "42765",
                tmdb_id: "95479"
            },
            {
                title: "Demon Slayer: Kimetsu no Yaiba",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx101922-WBsBl0ClmgYL.jpg",
                banner: "https://images.metahub.space/background/medium/tt9335498/img",
                score: "8.6",
                imdb_id: "tt9335498",
                mal_id: "38000",
                anilist_id: "101922",
                kitsu_id: "41370",
                tmdb_id: "85937"
            },
            {
                title: "Attack on Titan",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx16498-buvcRTBx4NSm.jpg",
                banner: "https://images.metahub.space/background/medium/tt2560140/img",
                score: "9.1",
                imdb_id: "tt2560140",
                mal_id: "16498",
                anilist_id: "16498",
                kitsu_id: "7442",
                tmdb_id: "1429"
            },
            {
                title: "Frieren: Beyond Journey's End",
                cover: "https://media.kitsu.app/anime/46474/poster_image/large-ec9b98dd5fbf8f92532d1edb45f9e882.jpeg",
                banner: "https://images.metahub.space/background/medium/tt22248376/img",
                score: "8.9",
                imdb_id: "tt22248376",
                mal_id: "52991",
                anilist_id: "154587",
                kitsu_id: "46474",
                tmdb_id: "209867"
            },
            {
                title: "Death Note",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx1535-kUgkcrfOrkUM.jpg",
                banner: "https://images.metahub.space/background/medium/tt0877057/img",
                score: "8.9",
                imdb_id: "tt0877057",
                mal_id: "1535",
                anilist_id: "1535",
                kitsu_id: "1376",
                tmdb_id: "13916"
            },
            {
                title: "ONE PIECE",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21-ELSYx3yMPcKM.jpg",
                banner: "https://images.metahub.space/background/medium/tt0388629/img",
                score: "8.9",
                imdb_id: "tt0388629",
                mal_id: "21",
                anilist_id: "21",
                kitsu_id: "12",
                tmdb_id: "37854"
            },
            {
                title: "Fullmetal Alchemist: Brotherhood",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx5114-nSWCgQlmOMtj.jpg",
                banner: "https://images.metahub.space/background/medium/tt1355642/img",
                score: "9.1",
                imdb_id: "tt1355642",
                mal_id: "5114",
                anilist_id: "5114",
                kitsu_id: "3936",
                tmdb_id: "31911"
            },
            {
                title: "Chainsaw Man",
                cover: "https://media.kitsu.app/anime/43806/poster_image/large-815d6008fb3b56f4291b9f0ffa05cd8f.jpeg",
                banner: "https://images.metahub.space/background/medium/tt13616990/img",
                score: "8.4",
                imdb_id: "tt13616990",
                mal_id: "44511",
                anilist_id: "127230",
                kitsu_id: "43806",
                tmdb_id: "114410"
            },
            {
                title: "Hunter x Hunter (2011)",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx11061-y5gsT1hoHuHw.png",
                banner: "https://images.metahub.space/background/medium/tt2098220/img",
                score: "9.0",
                imdb_id: "tt2098220",
                mal_id: "11061",
                anilist_id: "11061",
                kitsu_id: "6448",
                tmdb_id: "46298"
            },
            {
                title: "Bleach: Thousand-Year Blood War",
                cover: "https://media.kitsu.app/anime/43078/poster_image/large-bf36dc3ed0097c8b8c49e064bf0eaa79.jpeg",
                banner: "https://images.metahub.space/background/medium/tt14986406/img",
                score: "9.0",
                imdb_id: "tt14986406",
                mal_id: "41467",
                anilist_id: "114446",
                kitsu_id: "43078",
                tmdb_id: "126958"
            },
            {
                title: "Solo Leveling",
                cover: "https://media.kitsu.app/anime/46231/poster_image/large-cdadff31f42490b9f48a035939a01a92.jpeg",
                banner: "https://images.metahub.space/background/medium/tt21209876/img",
                score: "8.3",
                imdb_id: "tt21209876",
                mal_id: "52299",
                anilist_id: "151807",
                kitsu_id: "46231",
                tmdb_id: "211089"
            },
            {
                title: "Spy x Family",
                cover: "https://media.kitsu.app/anime/45398/poster_image/large-c26c1e0b77e881fcd66475af6bd22c57.jpeg",
                banner: "https://images.metahub.space/background/medium/tt13706018/img",
                score: "8.3",
                imdb_id: "tt13706018",
                mal_id: "50265",
                anilist_id: "140960",
                kitsu_id: "45340",
                tmdb_id: "120089"
            },
            {
                title: "Vinland Saga",
                cover: "https://media.kitsu.app/anime/poster_images/41084/large.jpg",
                banner: "https://images.metahub.space/background/medium/tt10233448/img",
                score: "8.8",
                imdb_id: "tt10233448",
                mal_id: "37521",
                anilist_id: "101348",
                kitsu_id: "41104",
                tmdb_id: "89456"
            },
            {
                title: "One-Punch Man",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21087-B5DHjqZ3kW4b.jpg",
                banner: "https://images.metahub.space/background/medium/tt4508902/img",
                score: "8.5",
                imdb_id: "tt4508902",
                mal_id: "30276",
                anilist_id: "21087",
                kitsu_id: "10740",
                tmdb_id: "63926"
            },
            {
                title: "My Hero Academia",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx21459-nYh85uj2Fuwr.jpg",
                banner: "https://images.metahub.space/background/medium/tt5626028/img",
                score: "8.1",
                imdb_id: "tt5626028",
                mal_id: "31964",
                anilist_id: "21459",
                kitsu_id: "11470",
                tmdb_id: "65930"
            },
            {
                title: "Tokyo Ghoul",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/medium/b20605-k665mVkSug8D.jpg",
                banner: "https://images.metahub.space/background/medium/tt3741634/img",
                score: "7.8",
                imdb_id: "tt3741634",
                mal_id: "22319",
                anilist_id: "20605",
                kitsu_id: "8336",
                tmdb_id: "61374"
            },
            {
                title: "Sword Art Online",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx11757-SxYDUzdr9rh2.jpg",
                banner: "https://images.metahub.space/background/medium/tt2250192/img",
                score: "7.5",
                imdb_id: "tt2250192",
                mal_id: "11757",
                anilist_id: "11757",
                kitsu_id: "6686",
                tmdb_id: "45782"
            },
            {
                title: "Naruto",
                cover: "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/bx20-dE6UHbFFg1A5.jpg",
                banner: "https://images.metahub.space/background/medium/tt0409591/img",
                score: "8.2",
                imdb_id: "tt0409591",
                mal_id: "20",
                anilist_id: "20",
                kitsu_id: "11",
                tmdb_id: "46260"
            },
            {
                title: "Mob Psycho 100",
                cover: "https://media.kitsu.app/anime/11578/poster_image/large-e969f8a688549dd8e02ffd59f49122e9.jpeg",
                banner: "https://images.metahub.space/background/medium/tt5897304/img",
                score: "8.5",
                imdb_id: "tt5897304",
                mal_id: "32182",
                anilist_id: "21507",
                kitsu_id: "11578",
                tmdb_id: "67075"
            },
            {
                title: "Cyberpunk: Edgerunners",
                cover: "https://media.kitsu.app/anime/43248/poster_image/large-a9fe312b804fd8067d13c5ca4bef3ae6.jpeg",
                banner: "https://images.metahub.space/background/medium/tt12590266/img",
                score: "8.6",
                imdb_id: "tt12590266",
                mal_id: "42310",
                anilist_id: "120377",
                kitsu_id: "43248",
                tmdb_id: "105248"
            }
        ];

        // Randomize initial starting anime from curated list
        sampleAnimeIndex = Math.floor(Math.random() * CURATED_POSTER_SAMPLES.length);
        recentAnimeSampleIndices = [sampleAnimeIndex];

        // Eagerly preload artwork pairs (portrait & landscape) into browser image cache
        // to prevent main-thread decoding jank when toggling shapes on mobile devices.
        function preloadArtworkPair(sample) {
            if (!sample) return;
            const safeCurated = CURATED_POSTER_SAMPLES[sampleAnimeIndex % CURATED_POSTER_SAMPLES.length];
            const pUrl = sample.cover || sample.clean_poster || safeCurated.cover;
            const lUrl = (sample.banner && sample.banner !== sample.cover && sample.banner !== sample.clean_poster)
                ? sample.banner
                : (sample.imdb_id ? `https://images.metahub.space/background/medium/${sample.imdb_id}/img` : (sample.backdrop || safeCurated.banner));
            if (pUrl) {
                const img1 = new Image();
                img1.src = pUrl;
            }
            if (lUrl) {
                const img2 = new Image();
                img2.src = lUrl;
            }
        }

        function setArtworkPreviewShape(shape) {
            if (artworkPreviewShape === shape) return;
            artworkPreviewShape = shape;
            const btnPortrait = document.getElementById('btnPreviewPortrait');
            const btnLandscape = document.getElementById('btnPreviewLandscape');
            if (btnPortrait && btnLandscape) {
                for (const [button, value] of [[btnPortrait, 'portrait'], [btnLandscape, 'landscape']]) {
                    const isActive = shape === value;
                    button.classList.toggle('active', isActive);
                    button.setAttribute('aria-pressed', String(isActive));
                }
            }
            updateArtworkLivePreview();
        }

        function setArtworkPreviewState(state) {
            if (artworkPreviewState === state) return;
            artworkPreviewState = state;
            const btnAiring = document.getElementById('btnPreviewAiring');
            const btnNormal = document.getElementById('btnPreviewNormal');
            if (btnAiring && btnNormal) {
                for (const [button, value] of [[btnAiring, 'airing'], [btnNormal, 'normal']]) {
                    const isActive = state === value;
                    button.classList.toggle('active', isActive);
                    button.setAttribute('aria-pressed', String(isActive));
                }
            }
            updateArtworkLivePreview();
        }

        function navigateArtworkSample(direction = 1) {
            const activePool = (userWatchlistSamplePool && userWatchlistSamplePool.length > 0)
                ? userWatchlistSamplePool
                : CURATED_POSTER_SAMPLES;

            if (activePool.length > 1) {
                sampleAnimeIndex = (sampleAnimeIndex + direction + activePool.length) % activePool.length;
            } else {
                sampleAnimeIndex = 0;
            }
            const chosenSample = activePool[sampleAnimeIndex] || CURATED_POSTER_SAMPLES[0];
            preloadArtworkPair(chosenSample);

            // Preload adjacent neighbors for instant response
            if (activePool.length > 1) {
                const nextSample = activePool[(sampleAnimeIndex + 1) % activePool.length];
                const prevSample = activePool[(sampleAnimeIndex - 1 + activePool.length) % activePool.length];
                preloadArtworkPair(nextSample);
                preloadArtworkPair(prevSample);
            }

            updateArtworkLivePreview(true);
        }

        function cycleArtworkSample() {
            navigateArtworkSample(1);
        }

        async function initUserWatchlistPreview() {
            if (window.isGuestUser || !window.hasTrackersConnected || !window.currentUserId) {
                return;
            }
            try {
                const candidates = ['comb_watching', 'anilist_watching', 'mal_watching', 'simkl_watching', 'kitsu_current'];
                for (const catId of candidates) {
                    try {
                        const items = await fetchCatalogItems(catId);
                        if (items && items.length > 0) {
                            const validItems = items.filter(it => {
                                const c = it.cover || it.clean_poster;
                                return c && (c.startsWith('http://') || c.startsWith('https://')) && !c.includes('/poster/');
                            });
                            if (validItems.length > 0) {
                                userWatchlistSamplePool = validItems;
                                sampleAnimeIndex = Math.floor(Math.random() * userWatchlistSamplePool.length);
                                recentAnimeSampleIndices = [sampleAnimeIndex];
                                preloadArtworkPair(userWatchlistSamplePool[sampleAnimeIndex]);
                                updateArtworkLivePreview();
                                break;
                            }
                        }
                    } catch (e) {}
                }
            } catch (err) {
                console.debug("Watchlist preview initialization skipped:", err);
            }
        }

        function resolveGenuinePoster(sample, shape, provider, rpdbKey, topKey, customPattern, fallbackUrl = '') {
            const isLandscape = (shape === 'landscape');
            const safeCurated = CURATED_POSTER_SAMPLES[sampleAnimeIndex % CURATED_POSTER_SAMPLES.length];
            const cleanFallback = fallbackUrl || (isLandscape
                ? ((sample.banner && sample.banner !== sample.cover && sample.banner !== sample.clean_poster) ? sample.banner : (sample.imdb_id ? `https://images.metahub.space/background/medium/${sample.imdb_id}/img` : (sample.backdrop || safeCurated.banner)))
                : (sample.cover || sample.clean_poster || safeCurated.cover));

            if (provider === 'rpdb' && rpdbKey && sample.imdb_id) {
                const endpoint = isLandscape ? 'backdrop-default' : 'poster-default';
                return `https://api.ratingposterdb.com/${encodeURIComponent(rpdbKey)}/imdb/${endpoint}/${sample.imdb_id}.jpg`;
            } else if (provider === 'top_poster' && topKey && sample.imdb_id) {
                const endpoint = isLandscape ? 'backdrop-default' : 'poster-default';
                return `https://api.top-posters.com/${encodeURIComponent(topKey)}/imdb/${endpoint}/${sample.imdb_id}.jpg`;
            } else if (provider === 'custom' && customPattern) {
                // Known portrait-only domains (like btttr.cc) or patterns without explicit landscape placeholders
                // fall back to the genuine 16:9 backdrop banner in landscape mode to prevent distorted cropping.
                const isBtttr = customPattern.includes('btttr.cc');
                const hasLandscapePlaceholder = customPattern.includes('{shape}') || customPattern.includes('{endpoint}') || customPattern.includes('backdrop');
                if (isLandscape && (isBtttr || !hasLandscapePlaceholder)) {
                    return cleanFallback;
                }

                const genericId = sample.mal_id || sample.anilist_id || sample.kitsu_id || sample.simkl_id || sample.imdb_id || sample.id || '';
                let res = customPattern
                    .replace(/{shape}/g, isLandscape ? 'landscape' : 'poster')
                    .replace(/{endpoint}/g, isLandscape ? 'backdrop-default' : 'poster-default')
                    .replace(/{id}/g, genericId)
                    .replace(/{imdb_id}/g, sample.imdb_id || '')
                    .replace(/{mal_id}/g, sample.mal_id || '')
                    .replace(/{kitsu_id}/g, sample.kitsu_id || '')
                    .replace(/{anilist_id}/g, sample.anilist_id || '')
                    .replace(/{simkl_id}/g, sample.simkl_id || '')
                    .replace(/{tmdb_id}/g, sample.tmdb_id || '')
                    .replace(/{tvdb_id}/g, sample.tvdb_id || '')
                    .replace(/{title}/g, encodeURIComponent(sample.title || ''));
                if (res.startsWith('http://') || res.startsWith('https://')) {
                    return res;
                }
            }
            return cleanFallback;
        }

        let lastArtworkPreviewStateKey = '';

        function updateArtworkLivePreview(force = false) {
            if (!document.getElementById('tab-artwork')?.classList.contains('active')) return;
            const cardEl = document.getElementById('artworkPreviewCard');
            const imgEl = document.getElementById('artworkPreviewImg');
            const spinnerEl = document.getElementById('artworkPreviewSpinner');

            if (!cardEl || !imgEl) return;

            const activePool = (userWatchlistSamplePool && userWatchlistSamplePool.length > 0)
                ? userWatchlistSamplePool
                : CURATED_POSTER_SAMPLES;

            if (sampleAnimeIndex >= activePool.length) {
                sampleAnimeIndex = 0;
            }
            const sample = activePool[sampleAnimeIndex] || CURATED_POSTER_SAMPLES[0];

            const badgeStyleInput = document.getElementById('badge_style');
            const badgeStyle = badgeStyleInput ? badgeStyleInput.value : 'modern';

            const providerInput = document.getElementById('poster_provider');
            const provider = providerInput ? providerInput.value : 'none';
            const rpdbKey = (document.getElementById('rpdb_api_key')?.value || '').trim();
            const topKey = (document.getElementById('top_poster_key')?.value || '').trim();
            const customPattern = (document.getElementById('custom_poster_pattern')?.value || '').trim();

            const isLandscape = (artworkPreviewShape === 'landscape');
            const shapeChanged = cardEl.classList.contains('landscape') !== isLandscape;
            cardEl.classList.toggle('landscape', isLandscape);

            // Guests only preview Poster Art Cover Provider without new episode overlays
            const isAiring = (!window.isGuestUser && artworkPreviewState === 'airing');

            const safeCurated = CURATED_POSTER_SAMPLES[sampleAnimeIndex % CURATED_POSTER_SAMPLES.length];
            const cleanFallback = isLandscape
                ? ((sample.banner && sample.banner !== sample.cover && sample.banner !== sample.clean_poster) ? sample.banner : (sample.imdb_id ? `https://images.metahub.space/background/medium/${sample.imdb_id}/img` : (sample.backdrop || safeCurated.banner)))
                : (sample.cover || sample.clean_poster || safeCurated.cover);

            let targetImgUrl = '';
            let stateKey = '';

            if (isAiring) {
                // In New Episode mode, the clean fallback poster is ALWAYS used across all providers.
                // Poster provider and API keys DO NOT affect this mode.
                const trackerParam = (window.userTrackersList && window.userTrackersList.length > 0)
                    ? window.userTrackersList.join('+')
                    : 'mal+anilist';
                const shapeParam = isLandscape ? 'landscape' : 'poster';
                const userId = window.currentUserId || 'guest_preview';
                targetImgUrl = `/${userId}/poster/preview_${sampleAnimeIndex}.jpg?url=${encodeURIComponent(cleanFallback)}&badge=new&tracker=${trackerParam}&style=${badgeStyle}&shape=${shapeParam}`;
                if (force) {
                    targetImgUrl += `&v=${Date.now()}`;
                }
                stateKey = `airing_${sampleAnimeIndex}_${artworkPreviewShape}_${badgeStyle}_${trackerParam}`;
            } else {
                // In Poster Art mode, show genuine provider artwork (or clean fallback if no key/provider configured)
                targetImgUrl = resolveGenuinePoster(sample, artworkPreviewShape, provider, rpdbKey, topKey, customPattern, cleanFallback);
                stateKey = `normal_${sampleAnimeIndex}_${artworkPreviewShape}_${targetImgUrl}`;
            }

            const currentSrc = imgEl.getAttribute('src');

            // If it already loaded with identical settings, keep existing image without flashing spinner
            if (!force && lastArtworkPreviewStateKey === stateKey && currentSrc) {
                if (imgEl.complete && spinnerEl) {
                    spinnerEl.classList.add('d-none');
                }
                return;
            }

            // If the target URL is already the exact image currently displayed, avoid re-fetching or flashing spinner
            if (!force && currentSrc === targetImgUrl) {
                lastArtworkPreviewStateKey = stateKey;
                if (spinnerEl) spinnerEl.classList.add('d-none');
                return;
            }

            lastArtworkPreviewStateKey = stateKey;

            if (spinnerEl) spinnerEl.classList.remove('d-none');
            if (shapeChanged) imgEl.classList.add('is-shape-changing');

            imgEl.onerror = function() {
                imgEl.classList.remove('is-shape-changing');
                if (spinnerEl) spinnerEl.classList.add('d-none');
                const safeUrl = isLandscape ? safeCurated.banner : safeCurated.cover;
                if (isAiring && !imgEl.dataset.fallbackRetried) {
                    imgEl.dataset.fallbackRetried = "1";
                    const trackerParam = (window.userTrackersList && window.userTrackersList.length > 0)
                        ? window.userTrackersList.join('+')
                        : 'mal+anilist';
                    const shapeParam = isLandscape ? 'landscape' : 'poster';
                    const userId = window.currentUserId || 'guest_preview';
                    imgEl.src = `/${userId}/poster/preview_${sampleAnimeIndex}.jpg?url=${encodeURIComponent(safeUrl)}&badge=new&tracker=${trackerParam}&style=${badgeStyle}&shape=${shapeParam}&v=${Date.now()}`;
                } else if (imgEl.src !== safeUrl) {
                    imgEl.dataset.fallbackRetried = "";
                    imgEl.onerror = null;
                    imgEl.src = safeUrl;
                }
            };
            imgEl.onload = function() {
                imgEl.classList.remove('is-shape-changing');
                imgEl.dataset.fallbackRetried = "";
                if (spinnerEl) spinnerEl.classList.add('d-none');
            };

            imgEl.src = targetImgUrl;
            if (imgEl.complete && spinnerEl) {
                spinnerEl.classList.add('d-none');
            }
        }

        window.setArtworkPreviewShape = setArtworkPreviewShape;
        window.setArtworkPreviewState = setArtworkPreviewState;
        window.navigateArtworkSample = navigateArtworkSample;
        window.cycleArtworkSample = cycleArtworkSample;
        window.updateArtworkLivePreview = updateArtworkLivePreview;

        // Initialize preview on page load
        if (typeof initUserWatchlistPreview === "function") {
            initUserWatchlistPreview();
        }
