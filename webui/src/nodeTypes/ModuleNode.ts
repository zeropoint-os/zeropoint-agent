import { ModuleCreator } from '../creators/ModuleCreator';
import { creator } from './registry';

@creator(ModuleCreator)
export class ModuleNode {
    static get type() {
        return 'module';
    }
}
