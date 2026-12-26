import './modelingStudio.css';

import { ModelingStudioMessageCard } from './MessageCards';
import { ModelingStudioRuntime } from './ModelingStudioRuntime';
import { MODELING_PLUGIN_ID } from './store';

export const applicationPluginId = MODELING_PLUGIN_ID;
export const applicationPluginMessageCard = ModelingStudioMessageCard;
export const applicationPluginTaskRuntime = ModelingStudioRuntime;
